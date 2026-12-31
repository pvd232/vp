"""Rank eligible zones for a single CPU or GPU worker."""

import math
import re
import time
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import urlencode

from . import costs, forecast_storage, progress
from .cloud import ApiError, Cloud
from .network import egress
from .runtime_inputs import fingerprint

GPU_MACHINE = "g2-standard-4"
ADVICE_TTL = 120
ADVICE_ROOT = Path.home() / ".cache/vp/spot-advice-v1"
MIN_SPOT_SECONDS = 3600


def search_regions(cloud, kind, region=None):
    """Discover Google Cloud regions; an explicit location overrides defaults."""
    if region and region != "us":
        return (region,)
    if not region and cloud.settings.regions:
        return cloud.settings.regions
    params = {"maxResults": 500, "fields": "nextPageToken,items/name"}
    regions, tokens = set(), set()
    while True:
        page = cloud.call("/regions?" + urlencode(params))
        regions.update(item["name"] for item in page.get("items", []))
        token = page.get("nextPageToken")
        if not token:
            break
        if token in tokens:
            raise RuntimeError("Repeated GCP region inventory page")
        tokens.add(token)
        params["pageToken"] = token
    if region == "us" or (not region and kind == "cpu"):
        regions = {r for r in regions if r.startswith("us-")}
    return tuple(sorted(regions, key=lambda r: (r != "us-east4", r)))


def diagnostic_regions(settings):
    """Check an initial region during setup."""
    return settings.regions or ("us-east4",)


@dataclass(frozen=True)
class Request:
    """Immutable worker specification shared by placement, admission and pricing."""

    kind: str
    model: str
    seconds: int
    region: str | None = None
    flex_wait: int = 0
    image: str | None = None
    nat: str = "ephemeral"
    machine_type: str | None = None
    data_region: str | None = None
    disk_gib: int | None = None
    prefer_ready_network: bool = False
    accelerator: str | None = None
    accelerator_count: int = 1
    zone: str | None = None
    refresh: bool = False
    workload: costs.Workload | None = None
    forecast: bool = False

    def __post_init__(self):
        if self.kind not in ("cpu", "gpu"):
            raise ValueError("Choose cpu or gpu.")
        for identifier in (self.region, self.zone, self.machine_type, self.accelerator):
            if identifier is not None and not re.fullmatch(r"[a-zA-Z0-9_-]+", identifier):
                raise ValueError("Expected a provider resource identifier")
        if self.zone and self.region:
            raise ValueError("Specify a region or a zone")
        if self.disk_gib is not None and (
            type(self.disk_gib) is not int or self.disk_gib < 10
        ):
            raise ValueError("Invalid boot disk capacity")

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


def recommendations(response, req, zones):
    """Ignore unknown scores, other shapes and split placements."""
    for item in response.get("recommendations", []):
        scores = item.get("scores", {})
        prob = scores.get("obtainability")
        if type(prob) not in (int, float) or not 0 <= prob <= 1:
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
            if not math.isfinite(seconds):
                continue
        yield zone, prob, seconds


def forecast(cloud, req, region, zones, *, advisor=None):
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
    if req.accelerator:
        body["instanceProperties"]["guestAccelerators"] = [
            {"acceleratorType": req.accelerator, "acceleratorCount": req.accelerator_count}
        ]
    url = f"https://compute.googleapis.com/compute/beta/projects/{cloud.project}/regions/{region}/advice/capacity"
    if req.model == "SPOT":
        # A regional request can return only one zone. Ask about each supported
        # zone once and only accept a score for the exact placement queried.
        def ask(zone):
            query = {
                **body,
                "distributionPolicy": {
                    "targetShape": "ANY_SINGLE_ZONE",
                    "zones": [{"zone": "zones/" + zone}],
                },
            }
            return cloud.call(url, "POST", query)

        # Consume in provider order so diagnostics never depend on timing.
        pending = {zone: advisor.submit(ask, zone) for zone in zones} if advisor else {}
        rows = []
        unavailable = []
        for zone in zones:
            try:
                reply = pending[zone].result() if advisor else ask(zone)
            except (ApiError, OSError) as error:
                if isinstance(error, ApiError) and error.status in (401, 403):
                    raise
                unavailable.append(f"{zone}: {error}")
                continue
            matches = list(recommendations(reply, req, [zone]))
            if matches:
                rows.append(max(matches, key=lambda x: (x[1], x[2])))
        return rows, "\n".join(unavailable) or "zonal capacity advisor"
    if req.zone:
        body["distributionPolicy"]["zones"] = [{"zone": "zones/" + req.zone}]
    try:
        reply = cloud.call(url, "POST", body)
    except ApiError as error:
        # Beta currently drops maxRunDuration in some regions. Leave admission
        # to the Flex scheduler, never infer a Flex probability from Spot.
        if error.status == 400:
            return fallback, str(error)
        raise
    rows = list(recommendations(reply, req, zones))
    return rows, "capacity advisor"


def machine_inventory(cloud, filter_expression):
    """Stream zonal machine definitions, rejecting partial catalog results."""
    params = {
        "filter": filter_expression,
        "maxResults": 500,
        "returnPartialSuccess": "true",
        "fields": "nextPageToken,unreachables,items/*(warning/code,machineTypes(name,zone,guestCpus,accelerators))",
    }
    tokens = set()
    while True:
        page = cloud.call("/aggregated/machineTypes?" + urlencode(params))
        items = page.get("items") if isinstance(page, dict) else None
        if not isinstance(items, dict) or page.get("unreachables"):
            raise ValueError("Incomplete Compute machine inventory")
        for scope, group in items.items():
            if not isinstance(group, dict) or group.get("warning", {}).get("code") not in (
                None, "NO_RESULTS_ON_PAGE"
            ):
                raise ValueError("Incomplete Compute machine inventory")
            for machine in group.get("machineTypes", []):
                zone = scope.removeprefix("zones/")
                if (
                    scope != f"zones/{zone}"
                    or machine.get("zone", "").rsplit("/", 1)[-1] != zone
                ):
                    raise ValueError("Incomplete Compute machine inventory")
                yield zone, machine
        token = page.get("nextPageToken")
        if not token:
            return
        if token in tokens:
            raise ValueError("Incomplete Compute machine inventory")
        tokens.add(token)
        params["pageToken"] = token


def offered_zones(cloud, req):
    """Fall back to zone GETs if the aggregate inventory is unavailable."""
    zones = set()
    try:
        for zone, machine in machine_inventory(cloud, f"name = {req.machine}"):
            if machine.get("name") != req.machine:
                return None
            zones.add(zone)
    except (ApiError, OSError, ValueError):
        return None
    return zones


# Compute lists these GPUs separately from their N1 hosts.
N1_COUNTS = {
    "nvidia-tesla-t4": (1, 2, 4),
    "nvidia-tesla-p4": (1, 2, 4),
    "nvidia-tesla-p100": (1, 2, 4),
    "nvidia-tesla-v100": (1, 2, 4, 8),
    "nvidia-tesla-k80": (1, 2, 4, 8),
}


def hardware(cloud, options, machine, gpu, count, region, zone=None):
    """Resolve CLI hardware before pricing, forecasting and instance creation."""
    if not machine and not gpu:
        machine = options.get("machine")
        gpu = options.get("accelerator")
        if count is None:
            count = options.get("count")
    if not gpu:
        if count is not None:
            raise ValueError("--count requires --gpu")
        return machine, None, 1
    if count is not None and count < 1:
        raise ValueError("--count must be positive")

    counts = N1_COUNTS.get(gpu.removesuffix("-vws"))
    if counts:
        machine = machine or "n1-standard-4"
        if not machine.startswith(("n1-", "custom-")) or (count or 1) not in counts:
            raise ValueError(f"{gpu} requires an N1 host and a GPU count in {counts}")
        return machine, gpu, count or 1

    # Preserve explicit provider-specific attachments outside the built-in families.
    if machine and not gpu.startswith(("nvidia-", "amd-")):
        return machine, gpu, count or 1

    progress.stage("Selecting GPU machine")
    regions = search_regions(cloud, "gpu", region) if not zone else (zone.rsplit("-", 1)[0],)
    candidates = []
    # Compute supports filtering on machine names, but not nested accelerators.
    for location, shape in machine_inventory(cloud, "name eq [ag][0-9].*"):
        if (zone and location != zone) or location.rsplit("-", 1)[0] not in regions:
            continue
        if machine and shape["name"] != machine:
            continue
        # Compute reports a single device even for 1/8, 1/4 and 1/2 RTX slices.
        if shape["name"] in {"g4-standard-6", "g4-standard-12", "g4-standard-24"}:
            continue
        for device in shape.get("accelerators", []):
            if device["guestAcceleratorType"].rsplit("/", 1)[-1] != gpu:
                continue
            quantity = device["guestAcceleratorCount"]
            if count is None or quantity == count:
                candidates.append((quantity, shape["guestCpus"], shape["name"]))
    if not candidates:
        target = f"{count} × {gpu}" if count else gpu
        raise ValueError(f"No compatible {machine or 'machine'} for {target} in the requested locations")
    # Built-in GPUs are included in the machine price and never attached again.
    return min(candidates)[2], None, 1


def _zones(cloud, req, region, offered):
    """Require provider confirmation even when the user specifies a zone."""
    # A complete aggregate catalog already names every supporting zone.
    # Launches and explicit locations still consult the region directly.
    if req.forecast and offered is not None and not req.zone and req.region in (None, "us"):
        zones = sorted(zone for zone in offered if zone.rsplit("-", 1)[0] == region)
    else:
        info = cloud.call(f"/regions/{region}")
        zones = [url.rsplit("/", 1)[-1] for url in sorted(info["zones"])]
    if req.zone:
        if req.zone not in zones:
            cloud.call(f"/zones/{req.zone}")
        zones = [req.zone]
    else:
        matches = (
            [zone for zone in zones if zone in offered]
            if offered is not None else [
                zone for zone in zones
                if cloud.call(f"/zones/{zone}/machineTypes/{req.machine}", missing=True)
            ]
        )
        # Attached accelerators have independent provider inventory. If its
        # endpoint is inaccessible, leave the decision to Compute admission.
        if req.accelerator:
            try:
                attached = [
                    zone for zone in matches
                    if cloud.call(f"/zones/{zone}/acceleratorTypes/{req.accelerator}", missing=True)
                ]
            except ApiError:
                attached = matches
            matches = attached
        # Explicit regions keep an admission path even for unlisted custom shapes.
        if matches or not req.region or req.region == "us":
            zones = matches
    if not zones:
        raise ValueError(f"{req.machine} absent from Compute machine inventory")
    return zones


def _valid_advice(values, now):
    if not isinstance(values, list) or len(values) != 3:
        return False
    checked, probability, uptime = values
    return (
        all(type(x) in (int, float) and 0 <= x < math.inf for x in values)
        and 0 <= now - checked < ADVICE_TTL
        and 0 <= probability <= 1
        and uptime >= 0
    )


def _read_advice(key):
    """Keep only exact, fresh observations. No prices, routing or authorization."""
    scores = forecast_storage.read(ADVICE_ROOT / key[:2], key, "scores")
    now = time.time()
    return {zone: values for zone, values in scores.items() if _valid_advice(values, now)}


def _save_advice(key, choices):
    now = time.time()
    scores = _read_advice(key)
    changed = False
    for row in choices:
        if row.get("advice_cached"):
            continue
        zone = row["zone"]
        values = [row["checked_at"], row["obtainability"], row["estimated_spot_seconds"]]
        if _valid_advice(values, now) and (zone not in scores or scores[zone][0] < values[0]):
            scores[zone] = values
            changed = True
    if changed:
        forecast_storage.write(ADVICE_ROOT / key[:2], key, "scores", scores)


def _network(cloud, req, region):
    if req.nat == "auto":
        return egress(cloud, region, req.nat, cached=not req.refresh)
    return egress(cloud, region, req.nat)


def _advice(cloud, req, region, zones, **options):
    checked = time.time()
    try:
        rows, source = forecast(cloud, req, region, zones, **options)
    except (ApiError, OSError, ValueError) as error:
        rows, source = [], str(error)
    return checked, rows, source


def regional(cloud, req, region, offered=None, routes=None, advisor=None, cached=None):
    """Discover provider locations and rank without making admission decisions."""
    hits = {}
    if req.zone:
        # A pinned plan has only one region. Start its independent checks
        # together, but never accept advice in place of location or access.
        with ThreadPoolExecutor(max_workers=2) as pool:
            location = pool.submit(_zones, cloud, req, region, offered)
            route = pool.submit(_network, cloud, req, region)
            checked, rows, source = _advice(cloud, req, region, [req.zone])
            zones = location.result()
            network = route.result()
    else:
        # Automatic searches already run regions in parallel. Check inventory
        # first to avoid network and forecast requests for unsupported shapes.
        zones = _zones(cloud, req, region, offered)
        if routes is None:
            network = _network(cloud, req, region)
            checked, rows, source = _advice(cloud, req, region, zones)
        else:
            route = routes.submit(_network, cloud, req, region)
            if cached:
                hits = {zone: cached[zone] for zone in zones if zone in cached}
            pending = [zone for zone in zones if zone not in hits]
            checked, rows, source = _advice(cloud, req, region, pending, advisor=advisor)
            rows.extend((zone, prob, uptime) for zone, (_, prob, uptime) in hits.items())
            network = route.result()
    # A forecast is advisory. Unscored zones remain eligible for admission.
    scored = {z for z, _, _ in rows}
    rows.extend((zone, None, None) for zone in zones if zone not in scored)
    return [
        {
            "zone": z,
            "region": region,
            "obtainability": p,
            "estimated_spot_seconds": s,
            "source": "zonal capacity advisor" if z in hits else source,
            "checked_at": hits[z][0] if z in hits else checked,
            **({"advice_cached": True} if z in hits else {}),
            "network": network,
        }
        for z, p, s in rows
    ]


def plan(cloud, req, *, regions=None, offered=None):
    """Rank placements using an explicit region or the configured region order."""
    progress.stage(f"Checking {req.kind.upper()} placement")
    if req.zone:
        regions = (req.zone.rsplit("-", 1)[0],)
    elif regions is None:
        regions = search_regions(cloud, req.kind, req.region)
    if not regions:
        raise ValueError("Choose a region with --region or configure regions.")
    choices = []
    excluded = {}
    broad = req.forecast and len(regions) > 1 and req.region in (None, "us")
    options = {}
    key = None
    if (
        (broad or req.refresh) and req.model == "SPOT"
        and isinstance(cloud, Cloud) and isinstance(cloud.account, str)
        and cloud.account and cloud.account != cloud.service_account
    ):
        # SPOT queries omit the requested duration. Ranking still uses it.
        key = fingerprint([
            cloud.project, cloud.account, cloud.service_account, req.kind,
            req.machine, req.model, req.accelerator, req.accelerator_count,
        ])
        if req.refresh:
            forecast_storage.discard(ADVICE_ROOT / key[:2])
            key = None
        else:
            options["cached"] = _read_advice(key)
    aggregate = broad or (req.kind == "gpu" and len(regions) > 3)
    if aggregate and offered is None:
        offered = offered_zones(cloud, req)
    if offered:
        options["offered"] = offered
    # Region tasks wait on independent pools. The limits apply to the whole
    # search, even when several regions have many eligible zones.
    with (
        ThreadPoolExecutor(max_workers=12) as routes,
        ThreadPoolExecutor(max_workers=32 if broad else 20) as advisor,
        ThreadPoolExecutor(max_workers=20 if broad else 10) as pool,
    ):
        if broad and req.model != "STANDARD":
            options["routes"] = routes
        if broad and req.model == "SPOT":
            options["advisor"] = advisor
        order = regions
        if broad and offered:
            # Start regions with more zonal requests first. Collect in the
            # original order to preserve region preferences and diagnostics.
            counts = Counter(zone.rsplit("-", 1)[0] for zone in offered)
            order = sorted(regions, key=counts.__getitem__, reverse=True)
        tasks = {r: pool.submit(regional, cloud, req, r, **options) for r in order}
        for region in regions:
            try:
                choices.extend(tasks[region].result())
            except (ApiError, ValueError, OSError) as exc:
                if isinstance(exc, ApiError) and (req.region or req.zone or exc.status in (401, 403)):
                    raise
                excluded[region] = str(exc)
            if len(tasks) > 1:
                done = sum(item.done() for item in tasks.values())
                progress.detail(f"{done}/{len(tasks)} regions checked")
    if key:
        _save_advice(key, choices)
    choices.sort(
        key=lambda x: (
            not x["network"].get("private_google_access"),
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
        **({"accelerator": req.accelerator, "accelerator_count": req.accelerator_count} if req.accelerator else {}),
        "model": req.model,
        "seconds": req.seconds,
        "flex_wait_seconds": req.flex_wait,
        "nat": req.nat,
        "ranked": choices,
        "excluded": excluded,
    }
