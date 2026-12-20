"""Rank eligible zones for a single CPU or GPU worker."""

import math
import re
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from urllib.parse import urlencode

from . import locations, progress
from .cloud import ApiError
from .network import egress

CPU_CORES = {f"e2-standard-{n}": n for n in (2, 4, 8, 16, 32)}
GPU_MACHINE = "g2-standard-4"
ADVICE_TTL = 120
MIN_SPOT_SECONDS = 3600
_DEFAULT_REGIONS = {
    "cpu": (
        "us-east4",
        *(r for r in locations.REGIONS if r.startswith("us-") and r != "us-east4"),
    ),
    "gpu": tuple(locations.REGIONS),
}


def search_regions(cloud, kind, region=None):
    """Share live worldwide discovery across launch, refresh and Spot comparison."""
    if region and region != "us":
        return (region,)
    if not region and (kind == "cpu" or cloud.settings.regions):
        return placement_regions(cloud.settings, kind)
    page = cloud.call("/regions?maxResults=500")
    if page.get("nextPageToken"):
        raise RuntimeError("Incomplete GCP region inventory")
    regions = sorted(
        r["name"]
        for r in page["items"]
        if region != "us" or r["name"].startswith("us-")
    )
    if not regions:
        raise ValueError("No matching Google Cloud regions")
    return regions


def diagnostic_regions(settings):
    """Check an initial region during setup. Placement evaluates all alternatives."""
    return settings.regions or _DEFAULT_REGIONS["cpu"][:1]


def placement_regions(settings, kind):
    """Use the configured order, falling back to resource-specific search areas."""
    return settings.regions or _DEFAULT_REGIONS[kind]


@dataclass(frozen=True)
class Request:
    """Immutable worker specification shared by placement, admission and pricing."""

    kind: str
    model: str
    seconds: int
    region: str | None = None
    flex_wait: int = 0
    image: str | None = None
    build_source: str | None = None
    test_image: bool = False
    nat: str = "ephemeral"
    machine_type: str | None = None
    data_region: str | None = None
    disk_gib: int | None = None
    cache_image: str | None = None
    cache_disk_gib: int = 50
    cache_image_id: str | None = None
    prefer_ready_network: bool = False

    def __post_init__(self):
        if self.kind not in ("cpu", "gpu"):
            raise ValueError("Choose cpu or gpu.")
        if self.disk_gib is not None and (
            type(self.disk_gib) is not int or self.disk_gib < 10
        ):
            raise ValueError("Invalid boot disk capacity")
        if type(self.cache_disk_gib) is not int or self.cache_disk_gib < 10:
            raise ValueError("Invalid environment cache disk capacity")
        if self.cache_image is not None:
            if self.build_source:
                raise ValueError("An image builder cannot attach an environment cache")
            if not isinstance(self.cache_image, str) or not re.fullmatch(
                r"(?:https://(?:www[.]googleapis[.]com|compute[.]googleapis[.]com)/compute/v1/)?"
                r"projects/[a-z][a-z0-9-]+/global/images/[a-z][a-z0-9-]+",
                self.cache_image,
            ):
                raise ValueError("Expected an exact environment cache image URL")
        if self.cache_image_id is not None and (
            self.cache_image is None
            or not isinstance(self.cache_image_id, str)
            or not self.cache_image_id.isascii()
            or not self.cache_image_id.isdecimal()
        ):
            raise ValueError("Invalid environment cache image identity")
        supported = CPU_CORES if self.kind == "cpu" else (GPU_MACHINE,)
        if self.machine not in supported:
            raise ValueError(
                f"Unsupported {self.kind.upper()} machine type. Choose "
                + ", ".join(supported)
            )

    @property
    def machine(self):
        """Return the requested VM shape or its resource-specific default."""
        if self.machine_type is not None:
            return self.machine_type
        return "e2-standard-2" if self.kind == "cpu" else GPU_MACHINE

    @property
    def disk(self):
        """Size each balanced persistent disk in GiB."""
        return self.disk_gib or (50 if self.kind == "cpu" else 120)

    @property
    def total_disk_gib(self):
        """Account for the boot disk and any private, auto-deleting cache/target."""
        return self.disk * (2 if self.build_source else 1) + (
            self.cache_disk_gib if self.cache_image else 0
        )


def remaining(quotas, metric):
    """Return unused units of a reported quota or None if unavailable."""
    if metric not in quotas:
        return None
    limit, usage = (quotas[metric].get(k) for k in ("limit", "usage"))
    if any(type(n) not in (int, float) or not math.isfinite(n) for n in (limit, usage)):
        raise ValueError(f"Unknown quota {metric}")
    return limit - usage


def check_quota(req, global_quotas, quotas):
    """Require sufficient global and regional quota for this exact shape."""
    # Compute omits some global limits for established projects. Enforce every
    # reported global cap and require the regional allocation metrics.
    requirements = {"CPUS": CPU_CORES[req.machine] if req.kind == "cpu" else 4}
    if req.kind == "gpu":
        requirements["NVIDIA_L4_GPUS"] = 1
    for key, needed in requirements.items():
        total = "CPUS_ALL_REGIONS" if key == "CPUS" else "GPUS_ALL_REGIONS"
        free = remaining(global_quotas, total)
        if free is not None and free < needed:
            raise ValueError(f"Insufficient {total}")
    requirements["SSD_TOTAL_GB"] = req.total_disk_gib
    for key, needed in requirements.items():
        dedicated = "PREEMPTIBLE_" + key
        if req.model != "STANDARD" and quotas.get(dedicated, {}).get("limit", 0) > 0:
            key = dedicated
        free = remaining(quotas, key)
        if free is None or free < needed:
            raise ValueError(f"Missing or insufficient {key}")


def recommendations(response, req, zones):
    """Ignore unknown scores, other shapes, split placements and short forecasts."""
    for item in response.get("recommendations", []):
        scores = item.get("scores", {})
        prob = scores.get("obtainability")
        if type(prob) not in (int, float) or not 0 < prob <= 1:
            continue
        shards = item.get("shards", [])
        if len(shards) != 1:
            continue
        shard = shards[0]
        zone = shard.get("zone", "").rsplit("/", 1)[-1]
        if (
            zone not in zones
            or shard.get("machineType") != req.machine
            or shard.get("instanceCount") != 1
            or shard.get("provisioningModel") != req.model
        ):
            continue
        seconds = None
        if req.model == "SPOT":
            duration = scores.get("estimatedUptime", "")
            if not isinstance(duration, str) or not re.fullmatch(
                r"[0-9]+(?:\.[0-9]{1,9})?s", duration
            ):
                continue
            seconds = float(duration[:-1])
            if not math.isfinite(seconds) or seconds < MIN_SPOT_SECONDS:
                continue
        yield zone, prob, seconds


def forecast(cloud, req, region, zones):
    """Query eligible capacity for a region in the active project."""
    fallback = [(zone, None, None) for zone in zones]
    if req.model == "STANDARD":
        return fallback, "standard"
    schedule = {"provisioningModel": req.model}
    if req.model == "FLEX_START":
        schedule["maxRunDuration"] = f"{req.seconds}s"
    body = {
        "instanceProperties": {"scheduling": schedule},
        "instanceFlexibilityPolicy": {
            "instanceSelections": {"vm": {"machineTypes": [req.machine]}}
        },
        "distributionPolicy": {"targetShape": "ANY_SINGLE_ZONE"},
        "size": 1,
    }
    url = f"https://compute.googleapis.com/compute/beta/projects/{cloud.project}/regions/{region}/advice/capacity"
    if req.model == "SPOT":
        # A regional request can return only one zone. Ask about each supported
        # zone once and only accept a score for the exact placement queried.
        rows = []
        unavailable = []
        for zone in zones:
            query = {
                **body,
                "distributionPolicy": {
                    "targetShape": "ANY_SINGLE_ZONE",
                    "zones": [{"zone": "zones/" + zone}],
                },
            }
            try:
                reply = cloud.call(url, "POST", query)
            except (ApiError, OSError) as error:
                if isinstance(error, ApiError) and error.status in (401, 403):
                    raise
                unavailable.append(f"{zone}: {error}")
                continue
            matches = list(recommendations(reply, req, [zone]))
            if matches:
                rows.append(max(matches, key=lambda x: (x[1], x[2])))
        if not rows:
            if len(unavailable) == len(zones):
                raise ValueError("; ".join(unavailable))
            raise ValueError("No valid Spot forecast meeting the one-hour floor")
        return rows, "zonal capacity advisor"
    try:
        reply = cloud.call(url, "POST", body)
    except ApiError as error:
        # Beta currently drops maxRunDuration in some regions. Leave admission
        # to the Flex scheduler, never infer a Flex probability from Spot.
        if error.status == 400 and (
            "maxRunDuration" in str(error)
            or "FLEX_START is not supported" in str(error)
        ):
            return fallback, "Flex advice unavailable, scheduler admission only"
        raise
    rows = list(recommendations(reply, req, zones))
    if not rows:
        raise ValueError("No positive Flex advice")
    return rows, "capacity advisor"


def offered_gpu_zones(cloud, req):
    """Read a complete filtered GPU machine inventory or fall back to zone GETs.

    Never interpret a partial or unauthorized aggregate response as stockout.
    The inventory describes machine support, not current capacity or quota.
    """
    params = {
        "filter": f"name = {req.machine}",
        "maxResults": 500,
        "returnPartialSuccess": "true",
        "fields": "nextPageToken,unreachables,items/*(warning/code,machineTypes(name,zone,accelerators))",
    }
    zones, tokens = set(), set()
    while True:
        try:
            page = cloud.call("/aggregated/machineTypes?" + urlencode(params))
        except (ApiError, OSError):
            return None
        if not isinstance(page, dict) or page.get("unreachables"):
            return None
        items = page.get("items")
        if not isinstance(items, dict):
            return None
        for scope, group in items.items():
            if not isinstance(group, dict) or group.get("warning", {}).get("code") not in (
                None, "NO_RESULTS_ON_PAGE"
            ):
                return None
            for machine in group.get("machineTypes", []):
                zone = scope.removeprefix("zones/")
                if (
                    scope != f"zones/{zone}"
                    or machine.get("zone", "").rsplit("/", 1)[-1] != zone
                    or machine.get("name") != req.machine
                ):
                    return None
                if any(
                    a.get("guestAcceleratorType") == "nvidia-l4"
                    and a.get("guestAcceleratorCount") == 1
                    for a in machine.get("accelerators", [])
                ):
                    zones.add(zone)
        token = page.get("nextPageToken")
        if not token:
            return zones
        if token in tokens:
            return None
        tokens.add(token)
        params["pageToken"] = token


def regional(cloud, req, region, global_quotas, offered=None):
    """Filter a region by quota, machine availability and egress policy."""
    if offered is not None and not any(z.rsplit("-", 1)[0] == region for z in offered):
        raise ValueError(f"{req.machine} not offered")
    info = cloud.call(f"/regions/{region}")
    if info["status"] != "UP":
        raise ValueError("Region unavailable")
    check_quota(req, global_quotas, {r["metric"]: r for r in info["quotas"]})
    zones = []
    for url in sorted(info["zones"]):
        zone = url.rsplit("/", 1)[-1]
        if zone.rsplit("-", 1)[0] != region:
            raise ValueError("Unexpected zone")
        if offered is not None:
            if zone in offered:
                zones.append(zone)
            continue
        machine = cloud.call(f"/zones/{zone}/machineTypes/{req.machine}", missing=True)
        if machine and (
            req.kind == "cpu"
            or any(
                x["guestAcceleratorType"] == "nvidia-l4"
                and x["guestAcceleratorCount"] == 1
                for x in machine.get("accelerators", [])
            )
        ):
            zones.append(zone)
    if not zones:
        raise ValueError(f"{req.machine} not offered")
    network = egress(cloud, region, req.nat)
    checked = time.time()
    rows, source = forecast(cloud, req, region, zones)
    return [
        {
            "zone": z,
            "region": region,
            "obtainability": p,
            "estimated_spot_seconds": s,
            "source": source,
            "checked_at": checked,
            "network": network,
        }
        for z, p, s in rows
    ]


def plan(cloud, req, *, regions=None):
    """Rank placements using an explicit region or the configured region order."""
    progress.stage(f"Checking {req.kind.upper()} capacity and quotas")
    if regions is None:
        regions = search_regions(cloud, req.kind, req.region)
    if not regions:
        raise ValueError("Choose a region with --region or configure regions.")
    global_quotas = {r["metric"]: r for r in cloud.call("")["quotas"]}
    choices = []
    excluded = {}
    # One filtered list replaces dozens of per-zone requests on worldwide GPU launches.
    offered = offered_gpu_zones(cloud, req) if req.kind == "gpu" and len(regions) > 3 else None
    with ThreadPoolExecutor(max_workers=10) as pool:
        tasks = {
            r: pool.submit(regional, cloud, req, r, global_quotas, **({"offered": offered} if offered is not None else {}))
            for r in regions
        }
        for region, task in tasks.items():
            try:
                choices.extend(task.result())
            except (ApiError, ValueError, OSError) as exc:
                if isinstance(exc, ApiError) and exc.status in (401, 403):
                    raise
                excluded[region] = str(exc)
            if len(tasks) > 1:
                done = sum(item.done() for item in tasks.values())
                progress.detail(f"{done}/{len(tasks)} regions checked")
    choices.sort(
        key=lambda x: (
            -(x["obtainability"] or 0),
            -min(req.seconds, x["estimated_spot_seconds"] or 0),
            x["network"]["create"],
            regions.index(x["region"]),
            x["zone"],
        )
    )
    return {
        "project": cloud.project,
        "machine": req.machine,
        "model": req.model,
        "seconds": req.seconds,
        "flex_wait_seconds": req.flex_wait,
        "nat": req.nat,
        "ranked": choices,
        "excluded": excluded,
    }
