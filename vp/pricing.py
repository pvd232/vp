"""Read-only cost estimates and Spot comparisons using Google's public USD catalog."""

import gzip
import hashlib
import json
import math
import os
import re
import shutil
import sys
import textwrap
import time
import zlib
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime
from html import unescape
from pathlib import Path
from tempfile import NamedTemporaryFile
from urllib.parse import urlencode
from urllib.request import Request as UrlRequest
from urllib.request import urlopen

from . import costs, latency, locations, progress
from .capacity_advisor import (
    MIN_SPOT_SECONDS,
    Request,
    hardware,
    offered_zones,
    plan,
    search_regions,
)
from .cloud import ApiError

CATALOG = "https://cloudbilling.googleapis.com/v1/services/6F81-5844-456A/skus"
FRESH_SECONDS = 3600
FALLBACK_SECONDS = 24 * FRESH_SECONDS
CACHE = Path.home() / ".cache/vp/compute-usd-v5.json"
PRICING = "https://cloud.google.com/products/compute/pricing/"
SPOT = "https://cloud.google.com/spot-vms/pricing"
# Provider pricing pages, rather than a list of shapes or SKU identifiers.
PAGES = (
    "accelerator-optimized",
    "general-purpose",
    "compute-optimized",
    "memory-optimized",
    "storage-optimized",
    "network-optimized",
)


def catalog(cloud):
    """Yield every page of Google's USD Compute Engine catalog."""
    params = {
        "currencyCode": "USD",
        "pageSize": 5000,
        "fields": "nextPageToken,skus(description,serviceRegions,category(usageType,resourceGroup),"
        "pricingInfo(pricingExpression(usageUnit,tieredRates(startUsageAmount,unitPrice))) )".replace(
            " ", ""
        ),
    }
    while True:
        page = cloud.call(CATALOG + "?" + urlencode(params))
        yield from page["skus"]
        if not page.get("nextPageToken"):
            return
        params["pageToken"] = page["nextPageToken"]


def save_cache(path, data):
    """Replace the local price cache atomically when writable."""
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        with NamedTemporaryFile(mode="w", dir=path.parent, delete=False) as tmp:
            json.dump(data, tmp)
        os.replace(tmp.name, path)
    except OSError as error:
        print(f"Price cache unavailable ({error})", file=sys.stderr)


def read_cache(path):
    """Read cached prices, treating missing or malformed data as a cache miss."""
    try:
        data = json.loads(path.read_text())
        if isinstance(data, dict):
            return data
    except (OSError, ValueError):
        pass
    return {}


def cell_text(cell):
    try:
        value = cell[3][1][1]
        return unescape(re.sub(r"<[^>]*>", "", value)).strip()
    except (IndexError, TypeError, KeyError):
        return ""


def published_rates(page):
    """Read Google's regional hourly machine totals from its pricing tables.

    The page embeds the same tables that its region/duration selectors render.
    Match columns by their visible headings and regions by their explicit labels;
    never infer either from their positions in the region selector.
    """
    match = re.search(r"AF_initDataCallback\(\{key: 'ds:0', hash: '[^']+', data:", page)
    if not match:
        raise ValueError("Google pricing table data unavailable")
    data, _ = json.JSONDecoder().raw_decode(page, match.end())
    observed = {}

    def visit(node):
        if not isinstance(node, list):
            return
        if (
            len(node) >= 4
            and isinstance(node[2], str)
            and (region := re.search(r"\(([a-z]+(?:-[a-z]+)*[0-9]+)\)$", node[2]))
            and isinstance(node[0], list)
            and isinstance(node[1], list)
        ):
            try:
                headers = [cell_text(c).lower().replace("*", "") for c in node[0][0][0]]
            except (IndexError, TypeError):
                headers = []
            if headers and headers[0] == "machine type":
                columns = {
                    "current spot pricing (usd)": "spot",
                    "price (usd)": "standard",
                    "default (usd)": "standard",
                    "dws flex-start price (usd)": "flex_start",
                }
                for row in node[1]:
                    try:
                        cells = row[0]
                        machine = cell_text(cells[0])
                    except (IndexError, TypeError):
                        continue
                    if not re.fullmatch(r"[a-z][a-z0-9]*(?:-[a-z0-9]+)+", machine):
                        continue
                    for index, heading in enumerate(headers):
                        model = columns.get(heading)
                        if not model or index >= len(cells):
                            continue
                        price = re.fullmatch(
                            r"\$([0-9,]+(?:\.[0-9]+)?) / 1 hour",
                            cell_text(cells[index]),
                        )
                        if price:
                            value = float(price[1].replace(",", ""))
                            if valid_rate(value):
                                observed.setdefault(
                                    (machine, region[1], model), set()
                                ).add(value)
                return
        for child in node:
            visit(child)

    visit(data)
    result = {}
    for (machine, region, model), values in observed.items():
        if len(values) == 1:
            result.setdefault(machine, {}).setdefault(region, {})[model] = next(
                iter(values)
            )
    return result


def provider_table(cloud, url):
    """Fetch the public pricing page without sending cloud credentials."""
    request = UrlRequest(
        url + "?hl=en&currency=USD",
        headers={"Accept-Language": "en-US", "Accept-Encoding": "gzip"},
    )
    with urlopen(request, context=cloud.context, timeout=45) as response:
        data = response.read()
        if response.headers.get("Content-Encoding") == "gzip":
            try:
                data = gzip.decompress(data)
            except (EOFError, zlib.error) as error:
                raise ValueError("Incomplete Google pricing page") from error
        return published_rates(data.decode("utf-8"))


def accelerator_key(name):
    """Normalize provider spelling without mapping accelerator models."""
    return tuple(
        word
        for word in re.findall(r"[a-z0-9]+", name.lower())
        if word not in ("tesla", "gpu")
    )


# Compute Engine exposes two guest CPUs on every E2 shared-core size.
# https://cloud.google.com/compute/docs/general-purpose-machines#e2_shared-core
E2_CORES = {"micro": 0.25, "small": 0.5, "medium": 1}
N1_SHARED = {"F1Micro": "f1-micro", "G1Small": "g1-small"}


def component_rates(skus):
    """Read unambiguous public machine, GPU and disk rates."""
    observed = {}
    for sku in skus:
        title = sku["description"].partition(" running in ")[0].partition(" in ")[0]
        category = sku["category"]
        usage = category["usageType"]
        name = title.removeprefix("Spot Preemptible ").removesuffix(
            " attached to Spot Preemptible VMs"
        )
        model = "spot" if title != name else "standard"
        if usage not in ("OnDemand", "Preemptible") or (
            model == "standard" and usage != "OnDemand"
        ):
            continue
        if title == "Balanced PD Capacity" and usage == "OnDemand":
            key, model, unit = "pd-balanced", "disk", "GiBy.mo"
        elif category.get("resourceGroup") in N1_SHARED:
            key = N1_SHARED[category["resourceGroup"]]
            unit = "h"
        elif host := re.fullmatch(
            r"([a-z0-9]+) (?:(Predefined|Custom) )?Instance (Core|Ram)",
            name,
            re.IGNORECASE,
        ):
            family, variant, resource = host.groups()
            key = f"host:{family.lower()}:{(variant or '').lower()}:{resource.lower()}"
            unit = "h" if resource.lower() == "core" else "GiBy.h"
        elif category.get("resourceGroup") == "GPU":
            if slice_ := re.fullmatch(
                r"(.+) \(([0-9]+) gpu slice\)", name, re.IGNORECASE
            ):
                key = f"slice:{'-'.join(accelerator_key(slice_[1]))}:{slice_[2]}"
            elif name.endswith(" GPU"):
                key = "-".join(accelerator_key(name))
            else:
                continue
            unit = "h"
        else:
            continue
        expr = sku["pricingInfo"][-1]["pricingExpression"]
        tiers = expr["tieredRates"]
        if (
            len(tiers) != 1
            or expr["usageUnit"] != unit
            or float(tiers[0].get("startUsageAmount", 0)) != 0
        ):
            continue
        price = tiers[0]["unitPrice"]
        if price.get("currencyCode") != "USD":
            continue
        nanos = int(price.get("units", 0)) * 10**9 + price.get("nanos", 0)
        if nanos <= 0:
            continue
        for region in sku["serviceRegions"]:
            observed.setdefault((key, region, model), set()).add(nanos)
    result = {}
    for (key, region, model), values in observed.items():
        if len(values) == 1:
            value = next(iter(values)) / 10**9
            if model == "disk":
                result.setdefault(key, {})[region] = value
            else:
                result.setdefault(key, {}).setdefault(region, {})[model] = value
    return result


def machine_shape(cloud, machine, region):
    """Read the actual machine resources, including custom types omitted from lists."""
    zones = cloud.call(f"/regions/{region}")["zones"]
    for url in zones:
        zone = url.rsplit("/", 1)[-1]
        shape = cloud.call(f"/zones/{zone}/machineTypes/{machine}", missing=True)
        if shape:
            return shape
    return {}


def component_quote(machine, shape, region, model, prices):
    """Compose exact provider component rates when no machine total is published."""

    def rate(key):
        return prices.get(key, {}).get(region, {}).get(model)

    family, _, variant = machine.partition("-")
    custom = "-custom-" in machine or family == "custom"
    if family == "custom":
        family = "n1"  # GCP's unprefixed custom machine names belong to N1.
    gpus = shape.get("accelerators", [])
    if len(gpus) == 1:
        gpu = gpus[0]
        native = "-".join(
            accelerator_key(gpu["guestAcceleratorType"].rsplit("/", 1)[-1])
        )
        series = variant.split("-", 1)[0].removesuffix("gpu")
        names = {f"{family}-{native}", f"{family}-{series}-{native}"}
        slices = set()
        for key in prices:
            if key.startswith("slice:"):
                _, name, quantity = key.split(":")
                value = rate(key)
                count = gpu["guestAcceleratorCount"]
                if (
                    name in names
                    and valid_rate(value)
                    and int(quantity) > 0
                    and count % int(quantity) == 0
                ):
                    slices.add(value * count / int(quantity))
        if len(slices) == 1:
            return slices.pop()
        if slices:
            return None
    cpus = shape.get("guestCpus")
    size = variant.removeprefix("custom-").split("-")[0]
    if family == "e2" and size in E2_CORES:
        cpus = E2_CORES[size]
    elif shape.get("isSharedCpu"):
        return None
    if (
        shape.get("bundledLocalSsds")
        or shape.get("scratchDisks")
        or machine.endswith("-ext")
    ):
        return None
    variants = ("custom",) if custom else ("", "predefined")
    core, ram = (
        {rate(f"host:{family}:{v}:{resource}") for v in variants} - {None}
        for resource in ("core", "ram")
    )
    if (
        len(core) != 1
        or len(ram) != 1
        or not cpus
        or not shape.get("memoryMb")
    ):
        return None
    total = core.pop() * cpus + ram.pop() * shape["memoryMb"] / 1024
    for gpu in gpus:
        value = rate(
            "-".join(accelerator_key(gpu["guestAcceleratorType"].rsplit("/", 1)[-1]))
        )
        if not valid_rate(value):
            return None
        total += value * gpu["guestAcceleratorCount"]
    return total


def shape_key(machine, accelerator=None, count=1):
    return (machine, accelerator, count) if accelerator else machine


def price_list(
    cloud, refresh, *, needed, disk=True, kind=None, allow_partial=False, forecast=False
):
    """Resolve requested shapes against live provider tables and billing SKUs."""
    # Only previews can reuse quotes up to the existing 24-hour fallback limit.
    max_age = FALLBACK_SECONDS if forecast else FRESH_SECONDS
    cache = read_cache(CACHE)
    now = time.time()
    fetched = []
    changed = False

    def source(key, fetch):
        nonlocal changed
        entry = cache.get(key, {})
        if (
            not isinstance(entry, dict)
            or not isinstance(entry.get("prices"), dict)
            or type(entry.get("fetched")) not in (float, int)
        ):
            entry = {}
        age = now - entry.get("fetched", 0)
        if refresh or not 0 <= age < max_age or "prices" not in entry:
            try:
                entry = {"fetched": time.time(), "prices": fetch()}
                cache[key] = entry
                changed = True
            except ApiError as error:
                if (
                    refresh
                    or error.status != 429
                    or not 0 <= age < FALLBACK_SECONDS
                    or not entry.get("prices")
                ):
                    raise
                print(str(error), file=sys.stderr)
                stamp = datetime.fromtimestamp(entry["fetched"], UTC).strftime(
                    "%Y-%m-%d %H:%M UTC"
                )
                print(f"Using cached prices from {stamp}.", file=sys.stderr)
        fetched.append(entry["fetched"])
        return entry["prices"]

    requests = set(needed)
    machines = {key[0] if isinstance(key, tuple) else key for key, _, _ in requests}
    rates = {}

    def merge(prices):
        for machine in machines & prices.keys():
            for region, models in prices[machine].items():
                target = rates.setdefault(machine, {}).setdefault(region, {})
                for model, price in models.items():
                    target.setdefault(model, price)

    predefined = {
        machine
        for machine in machines
        if "-custom-" not in machine and not machine.startswith("custom-")
    }
    # A GPU machine's published total already includes its CPU, RAM, GPU and
    # bundled storage. For attached GPUs, the base machine is priced separately.
    hosts = {
        (key[0] if isinstance(key, tuple) else key, region, model)
        for key, region, model in requests
    }
    attached = any(isinstance(key, tuple) for key, _, _ in requests)
    if kind == "gpu" and not attached:
        pages = (PAGES[0],)
    elif kind == "cpu" or attached:
        pages = (PAGES[1], PAGES[0], *PAGES[2:])
    else:
        pages = PAGES
    first_prices = None
    if any(model == "spot" and machine in predefined for machine, _, model in hosts):
        # A comparison needs both public tables. Overlap the downloads while
        # keeping Spot precedence and the normal fallback search order.
        if kind and any(model == "standard" for _, _, model in hosts):
            url = PRICING + pages[0]
            with ThreadPoolExecutor(max_workers=1) as pool:
                first_prices = pool.submit(source, url, lambda: provider_table(cloud, url))
                merge(source(SPOT, lambda: provider_table(cloud, SPOT)))
        else:
            merge(source(SPOT, lambda: provider_table(cloud, SPOT)))
    remaining = {
        (machine, region, model)
        for machine, region, model in hosts
        if machine in predefined and model not in rates.get(machine, {}).get(region, {})
    }
    for page in pages:
        if not remaining:
            break
        url = PRICING + page
        if first_prices is not None:
            prices, first_prices = first_prices.result(), None
        else:
            prices = source(url, lambda url=url: provider_table(cloud, url))
        merge(prices)
        remaining = {item for item in remaining if item[0] not in prices}
    shared = set(N1_SHARED.values()) | {"e2-" + size for size in E2_CORES}
    fallback = {
        (machine, region, model)
        for machine, region, model in hosts
        if model in ("spot", "standard")
        and model not in rates.get(machine, {}).get(region, {})
        and (
            machine in shared
            or not any(model in item for item in rates.get(machine, {}).values())
        )
    }
    components = {}
    catalog_error = None
    if disk or attached or fallback:
        try:
            components = source(CATALOG, lambda: component_rates(catalog(cloud)))
        except (OSError, RuntimeError, ValueError, KeyError, IndexError, TypeError) as error:
            if not allow_partial:
                raise
            # Machine tables remain usable. Attached GPUs still require a GPU
            # component below, so a host-only rate cannot become a GPU quote.
            catalog_error = str(error)
    # N1 shared-core SKUs already include memory.
    merge({name: components[name] for name in N1_SHARED.values() if name in components})
    shapes = {}
    for machine, region, model in fallback:
        if machine in N1_SHARED.values():
            continue
        # Only inspect a machine when the live catalog has candidate components.
        family = machine.split("-", 1)[0]
        if family == "custom":
            family = "n1"
        if not any(
            k.startswith((f"host:{family}:", f"slice:{family}-")) for k in components
        ):
            continue
        if machine not in shapes:
            shapes[machine] = next(
                (
                    shape
                    for candidate in sorted({r for m, r, _ in fallback if m == machine})
                    if (shape := machine_shape(cloud, machine, candidate))
                ),
                {},
            )
        quote = component_quote(machine, shapes[machine], region, model, components)
        if valid_rate(quote):
            rates.setdefault(machine, {}).setdefault(region, {})[model] = quote
    result = {"pd-balanced": components.get("pd-balanced", {})}
    for key, region, model in requests:
        machine = key[0] if isinstance(key, tuple) else key
        rate = rates.get(machine, {}).get(region, {}).get(model)
        if isinstance(key, tuple):
            _, accelerator, count = key
            gpu = (
                components.get("-".join(accelerator_key(accelerator)), {})
                .get(region, {})
                .get(model)
            )
            rate = rate + count * gpu if valid_rate(rate) and valid_rate(gpu) else None
        if valid_rate(rate):
            result.setdefault(key, {}).setdefault(region, {})[model] = rate
    if changed:
        save_cache(CACHE, cache)
    quote = {"fetched": min(fetched, default=now), "prices": result}
    if catalog_error is not None:
        quote["catalog_error"] = catalog_error
    return quote


def rate_model(model):
    return model.lower()


def valid_rate(value):
    """Accept only finite, positive numeric catalog rates."""
    return type(value) in (float, int) and 0 < value < math.inf


def hourly_label(row, model):
    """Keep plan and receipt estimates identical."""
    if "compute_usd_per_hour" not in row:
        return ""
    return f"${row['compute_usd_per_hour']:.5f}/h"


def compare(
    cloud,
    kind,
    region=None,
    refresh=False,
    *,
    machine_type=None,
    accelerator=None,
    accelerator_count=None,
):
    """Compare Spot eligibility and hourly rates for the configured worker shape."""
    progress.stage("Checking Spot regions")
    if kind not in ("cpu", "gpu"):
        raise ValueError("Choose cpu or gpu.")
    options = getattr(cloud.settings, kind)
    if kind == "gpu":
        machine_type, accelerator, accelerator_count = hardware(
            cloud, options, machine_type, accelerator, accelerator_count, region
        )
    elif machine_type is None:
        machine_type = options.get("machine")
    req = Request(
        kind,
        "SPOT",
        MIN_SPOT_SECONDS,
        machine_type=machine_type,
        accelerator=accelerator,
        accelerator_count=accelerator_count
        if accelerator_count is not None
        else options.get("count", 1),
        nat=cloud.settings.nat,
    )
    regions = search_regions(cloud, kind, region)
    return placement(cloud, req, regions=regions, refresh=refresh)


def _inventory_path(cloud, req, region):
    identity = [cloud.account, cloud.project, req.kind, req.machine, region]
    key = hashlib.sha256(json.dumps(identity).encode()).hexdigest()
    return CACHE.parent / "forecast-inventory-v1" / key[:2], key


def _inventory(cloud, req, region):
    """Cache broad discovery only. Capacity and network have separate lifetimes."""
    path, key = _inventory_path(cloud, req, region)
    data = read_cache(path)
    try:
        age = time.time() - data["checked"]
        regions, zones = data["regions"], data["zones"]
        if (
            data["key"] == key and 0 <= age < FRESH_SECONDS
            and all(isinstance(items, list) and items for items in (regions, zones))
            and all(re.fullmatch("[a-z0-9-]+", name) for name in regions + zones)
        ):
            return tuple(regions), set(zones), data["checked"]
    except (KeyError, TypeError):
        pass

    checked = time.time()
    with ThreadPoolExecutor(max_workers=1) as pool:
        offered = pool.submit(offered_zones, cloud, req)
        regions = search_regions(cloud, req.kind, region)
        zones = offered.result() or set()
    if regions and zones:
        save_cache(path, {"key": key, "checked": checked, "regions": regions, "zones": sorted(zones)})
    return regions, zones, checked


def placement(cloud, req, *, regions=None, refresh=False):
    """Share eligible placements and ranking between previews, launches and Spot."""
    refresh = refresh or req.refresh
    inventory = {}
    checked = None
    if regions is None:
        region = req.zone.rsplit("-", 1)[0] if req.zone else req.region
        if refresh and region in (None, "us"):
            try:
                path, _ = _inventory_path(cloud, req, region)
                path.unlink(missing_ok=True)
            except OSError:
                pass
        if req.forecast and not refresh and region in (None, "us") and not cloud.settings.regions:
            regions, inventory["offered"], checked = _inventory(cloud, req, region)
        else:
            regions = search_regions(cloud, req.kind, region)

    key = shape_key(req.machine, req.accelerator, req.accelerator_count)
    models = {"standard", "spot", rate_model(req.model)}
    disks = {}
    publishers = {}
    publisher = None
    if req.workload is not None and req.workload.publisher_seconds:
        publisher = costs.publisher_machine(req)
    with ThreadPoolExecutor(max_workers=1) as pool:
        needed = {(key, region, model) for region in regions for model in models}
        if publisher:
            needed.update((publisher, region, "standard") for region in regions)
        prices = pool.submit(
            price_list,
            cloud,
            refresh,
            needed=needed,
            forecast=req.forecast,
            disk=req.workload is not None,
            kind=None if publisher else req.kind,
            **({"allow_partial": True} if req.workload is not None else {}),
        )
        report = plan(cloud, req, regions=regions, **inventory)
        if checked is not None:
            report["inventory_checked_at"] = checked
        try:
            progress.stage("Looking up compute prices")
            data = prices.result()
            if "catalog_error" in data:
                report["pricing_error"] = data["catalog_error"]
            report["catalog_fetched_utc"] = datetime.fromtimestamp(
                data["fetched"], UTC
            ).isoformat(timespec="seconds")
            rates = data["prices"].get(key, {})
            if not isinstance(rates, dict):
                raise TypeError("Invalid compute rates")
            if isinstance(data["prices"].get("pd-balanced"), dict):
                disks = data["prices"]["pd-balanced"]
            if publisher and isinstance(data["prices"].get(publisher), dict):
                publishers = data["prices"][publisher]
        except (
            OSError,
            RuntimeError,
            ValueError,
            KeyError,
            IndexError,
            TypeError,
        ) as error:
            report["pricing_error"] = str(error)
            rates = {}
    report["usd_per_hour"] = {
        r: {
            k: v
            for k, v in (rates[r] if isinstance(rates.get(r), dict) else {}).items()
            if valid_rate(v)
        }
        for r in regions
    }
    rows = report.get("ranked", [])
    latency.annotate(rows)
    model = rate_model(req.model)
    for row in rows:
        rate = report["usd_per_hour"][row["region"]].get(model)
        if rate is not None:
            row["rate_model"] = model
            row["compute_usd_per_hour"] = rate
        if req.workload is not None:
            monthly = disks.get(row["region"])
            cpu = publishers.get(row["region"], {})
            hourly = cpu.get("standard") if isinstance(cpu, dict) else None
            costs.estimate(
                req,
                row,
                monthly if valid_rate(monthly) else None,
                hourly if valid_rate(hourly) else None,
            )

    def rank(row):
        # Unknown advice gets the middle forecast. Never invent an observed value.
        probability = row.get("obtainability")
        if probability is None:
            probability = 0.5
        ms = row.get("ssh_rtt_ms", row.get("estimated_ssh_rtt_ms", 100))
        rate = row.get("compute_usd_per_hour", math.inf)
        incomplete = 0
        if req.workload is not None:
            # A missing regional quote must not beat a priced one by omission.
            rate = row["cost_usd"] if row["cost_usd"] is not None else math.inf
            incomplete = len(row["cost_breakdown"]["missing"])
        elif req.nat == "auto" and row["network"]["create"]:
            # Only a new gateway requires another IP. Private access can coexist with NAT.
            # https://cloud.google.com/nat/pricing
            rate += 0.005
        score = rate / probability * (1 + 0.15 * ms / (ms + 100)) if probability else math.inf
        return (
            not math.isfinite(score),
            incomplete,
            score,
            bool(
                req.prefer_ready_network
                and not row["network"].get("private_google_access")
            ),
            bool(req.prefer_ready_network and row["network"]["create"]),
            bool(req.data_region and req.data_region != row["region"]),
        )

    rows.sort(key=rank)
    if "pricing_error" not in report:
        missing = {row["region"] for row in rows if "compute_usd_per_hour" not in row}
        if missing:
            label = model.replace("_", "-").capitalize()
            where = (
                ", ".join(sorted(missing)) if len(missing) <= 3 else f"{len(missing)} regions"
            )
            report["pricing_error"] = (
                f"No unique {label} quote for {req.machine} in {where}. "
                "A dash means the price is unknown."
            )
    return report


def compact_time(seconds):
    """Render forecast and lease lengths at their actual precision."""
    hours, rest = divmod(int(seconds), 3600)
    minutes, seconds = divmod(rest, 60)
    return (
        " ".join(
            f"{n}{unit}"
            for n, unit in ((hours, "h"), (minutes, "m"), (seconds, "s"))
            if n
        )
        or "0s"
    )


def distance(row):
    return f"~{row['distance_miles']:,} mi" if "distance_miles" in row else ""


def columns(rows, *, left, allow_vertical=False):
    """Choose one layout for the entire table, including missing observations."""
    if not rows:
        return []
    keys = list(rows[0])
    widths = {k: max(len(k), *(len(row[k]) for row in rows)) for k in keys}
    limit = shutil.get_terminal_size(fallback=(120, 24)).columns

    def fits():
        return sum(widths[k] for k in keys) + len(gap) * (len(keys) - 1) <= limit

    gap = "  "

    def line(row):
        return gap.join(
            (row[k] or "—").ljust(widths[k])
            if k in left
            else (row[k] or "—").rjust(widths[k])
            for k in keys
        ).rstrip()

    if not fits():
        gap = " "
    if not allow_vertical or fits():
        return [line({k: k for k in keys}), *map(line, rows)]

    # At phone widths, align labels vertically instead of splitting individual rows.
    lines = []
    width = max(map(len, keys))
    for row in rows:
        if lines:
            lines.append("")
        for k in keys:
            lines.extend(
                textwrap.wrap(
                    row[k] or "—",
                    width=max(width + 4, limit),
                    initial_indent=f"{k:<{width}}  ",
                    subsequent_indent=" " * (width + 2),
                )
            )
    return lines


def table(report):
    """Render a Spot comparison ordered by availability and price."""
    fetched = report.get("catalog_fetched_utc", "unavailable")
    rows = {row["region"]: row for row in report.get("ranked", [])}
    rates = report["usd_per_hour"]
    lines = [
        f"{report['machine']}   Compute only, USD/h   Catalog fetched {fetched}",
        "1h Spot forecast" + locations.heading(report),
    ]
    data = []

    def money(value):
        return f"{value:.5f}" if value else "-"

    order = [r for r in rows if r in rates]
    order.extend(
        sorted(
            rates.keys() - rows.keys(),
            key=lambda r: (r in report["excluded"], rates[r].get("spot", math.inf), r),
        )
    )
    for region in order:
        price = rates[region]
        spot, standard = price.get("spot"), price.get("standard")
        savings = f"{1 - spot / standard:.0%}" if spot and standard else "-"
        zones = "  ".join(
            row["zone"].rsplit("-", 1)[1]
            + (
                f" {row['obtainability']:.0%}"
                if row["obtainability"] is not None
                else " —"
            )
            for row in report["ranked"]
            if row["region"] == region
        )
        detail = zones or report["excluded"].get(region, "No qualifying zones")
        row = rows.get(region, {})
        data.append(
            {
                "Region": region,
                "City": row.get("city") or locations.REGIONS.get(region, ("",))[0],
                "Distance": distance(row),
                "Latency": latency.label(row),
                "Spot": money(spot),
                "Standard": money(standard),
                "Save": savings,
                "Obtainable by zone": detail,
            }
        )
    lines.extend(
        columns(data, left={"Region", "City", "Obtainable by zone"}, allow_vertical=True)
    )
    if report.get("pricing_error"):
        lines.append(report["pricing_error"])
    return "\n".join(lines)
