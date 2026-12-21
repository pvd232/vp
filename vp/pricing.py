"""Read-only cost estimates and Spot comparisons using Google's public USD catalog."""

import csv
import json
import math
import os
import shutil
import sys
import textwrap
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime
from pathlib import Path
from tempfile import NamedTemporaryFile
from urllib.parse import urlencode

from . import latency, locations, progress
from .capacity_advisor import (
    CPU_CORES,
    GPU_MACHINE,
    MIN_SPOT_SECONDS,
    Request,
    plan,
    search_regions,
)
from .cloud import ApiError

CATALOG = "https://cloudbilling.googleapis.com/v1/services/6F81-5844-456A/skus"
FRESH_SECONDS = 3600
FALLBACK_SECONDS = 24 * FRESH_SECONDS
CACHE = Path.home() / ".cache/vp/compute-usd-v2.json"
# Component SKUs are billed per vCPU, GiB of RAM and attached L4 respectively.
SHAPES = {
    **{
        machine: {"E2 Instance Core": cores, "E2 Instance Ram": 4 * cores}
        for machine, cores in CPU_CORES.items()
    },
    GPU_MACHINE: {"G2 Instance Core": 4, "G2 Instance Ram": 16, "Nvidia L4 GPU": 1},
}


def catalog(cloud):
    """Yield compute SKUs across every page of the public USD catalog."""
    params = {
        "currencyCode": "USD",
        "pageSize": 5000,
        "fields": "nextPageToken,skus(description,serviceRegions,category/usageType,"
        "pricingInfo(pricingExpression(usageUnit,tieredRates/unitPrice)))",
    }
    while True:
        page = cloud.call(CATALOG + "?" + urlencode(params))
        yield from page["skus"]
        if not page.get("nextPageToken"):
            return
        params["pageToken"] = page["nextPageToken"]


def totals(skus):
    """Sum complete, unambiguous component sets only. Keep integer nanos until the end."""
    components = {}
    for shape in SHAPES.values():
        for name in shape:
            spot = (
                name + " attached to Spot Preemptible VMs"
                if name == "Nvidia L4 GPU"
                else "Spot Preemptible " + name
            )
            components[name, "OnDemand"] = ("standard", name)
            components[spot, "Preemptible"] = ("spot", name)
    rates = {}
    for sku in skus:
        title, _, _ = sku["description"].partition(" running in ")
        match = components.get((title, sku["category"]["usageType"]))
        if (
            title.partition(" in ")[0] == "Balanced PD Capacity"
            and sku["category"]["usageType"] == "OnDemand"
        ):
            match = ("disk", "pd-balanced")
        if not match:
            continue
        model, name = match
        expr = sku["pricingInfo"][-1]["pricingExpression"]
        tiers = expr["tieredRates"]
        unit = "GiBy.h" if name.endswith("Ram") else "h"
        if len(tiers) != 1 or expr["usageUnit"] != (
            "GiBy.mo" if model == "disk" else unit
        ):
            continue
        price = tiers[0]["unitPrice"]
        if price.get("currencyCode") != "USD":
            continue
        nanos = int(price.get("units", 0)) * 10**9 + price.get("nanos", 0)
        for region in sku["serviceRegions"]:
            rates.setdefault((region, model), {}).setdefault(name, set()).add(nanos)

    result = {machine: {} for machine in SHAPES}
    result["pd-balanced"] = {}
    for (region, model), prices in rates.items():
        if model == "disk":
            amounts = prices["pd-balanced"]
            if len(amounts) == 1 and min(amounts) > 0:
                result["pd-balanced"][region] = min(amounts) / 10**9
            continue
        for machine, shape in SHAPES.items():
            if all(
                len(prices.get(name, ())) == 1 and min(prices[name]) > 0
                for name in shape
            ):
                total = sum(min(prices[name]) * count for name, count in shape.items())
                result[machine].setdefault(region, {})[model] = total / 10**9
    return result


def sku_price(cloud, item):
    """Read the public list rate, excluding commitment discounts."""
    sku, unit = item
    url = (
        f"https://cloudbilling.googleapis.com/v2beta/skus/{sku}/price?currencyCode=USD"
    )
    response = cloud.call(url)
    (rate,) = [
        p["rate"]
        for p in response["skuPrices"]
        if p["consumptionModelDescription"] == "Default"
    ]
    (tier,) = rate["tiers"]
    info = rate["unitInfo"]
    price = tier["listPrice"]
    if (
        price["currencyCode"] != "USD"
        or info["unit"] != unit
        or info["unitQuantity"]["value"] != "1"
        or tier["startAmount"]["value"] != "0"
    ):
        raise ValueError(f"Unexpected price units for {sku}")
    nanos = int(price.get("units", 0)) * 10**9 + price.get("nanos", 0)
    if nanos <= 0:
        raise ValueError(f"Invalid price for {sku}")
    return nanos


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


def worker_prices(cloud, needed, refresh, disk, catalog_cache):
    """Fetch each requested component once, even for several VMs in one zone."""
    with Path(__file__).with_name("compute-skus.csv").open() as f:
        index = {row["region"]: row for row in csv.DictReader(f)}
    parts = {}
    for machine, region, model in needed:
        row = index[region]
        parts[machine, region, model] = {
            (row[f"{model} {name}"], "GiBy.h" if name.endswith("Ram") else "h"): count
            for name, count in SHAPES[machine].items()
        }
    keys = {key for components in parts.values() for key in components}
    if disk:
        keys.update((index[r]["disk"], "GiBy.mo") for _, r, _ in needed)
    if any(not sku for sku, _ in keys):
        return None
    path = CACHE.with_name("compute-components-usd-v1.json")
    now = time.time()
    cache = read_cache(path)
    valid = {}
    for sku, unit in keys:
        entry = cache.get(sku)
        if (
            isinstance(entry, dict)
            and entry.get("unit") == unit
            and type(entry.get("nanos")) is int
            and entry["nanos"] > 0
            and type(entry.get("fetched")) in (float, int)
            and 0 <= now - entry["fetched"] < FALLBACK_SECONDS
        ):
            valid[sku, unit] = entry
    missing = sorted(
        k
        for k in keys
        if refresh or k not in valid or now - valid[k]["fetched"] >= FRESH_SECONDS
    )
    if (
        catalog_cache
        and now - catalog_cache["fetched"] < FRESH_SECONDS
        and (
            missing
            or all(
                entry["fetched"] <= catalog_cache["fetched"] for entry in valid.values()
            )
        )
    ):
        return catalog_cache
    # Seven pages currently cover the entire catalog.
    if len(missing) > 7:
        return None
    if missing:
        try:
            with ThreadPoolExecutor(max_workers=4) as pool:
                rates = list(pool.map(lambda k: sku_price(cloud, k), missing))
        except ApiError as error:
            if refresh or error.status != 429 or len(valid) != len(keys):
                raise
            print(str(error), file=sys.stderr)
            warn_stale(min(entry["fetched"] for entry in valid.values()))
        else:
            fetched = time.time()
            for key, rate in zip(missing, rates, strict=True):
                cache[key[0]] = valid[key] = {
                    "unit": key[1],
                    "nanos": rate,
                    "fetched": fetched,
                }
            save_cache(path, cache)
    values = {key: entry["nanos"] for key, entry in valid.items()}
    prices = {machine: {} for machine in (*SHAPES, "pd-balanced")}
    for (machine, region, model), components in parts.items():
        total = sum(values[key] * count for key, count in components.items())
        prices[machine].setdefault(region, {})[model] = total / 10**9
        if disk:
            prices["pd-balanced"][region] = (
                values[index[region]["disk"], "GiBy.mo"] / 10**9
            )
    return {
        "prices": prices,
        "fetched": min(entry["fetched"] for entry in valid.values()),
    }


def cached_prices(path, needed, disk=True):
    """Return a complete snapshot within the maximum fallback age."""
    data = read_cache(path)
    try:
        prices = data["prices"]
        if not all(isinstance(prices[m], dict) for m in (*SHAPES, "pd-balanced")):
            return None
        for machine, region, model in needed:
            if not prices[machine][region][model] or (
                disk and not prices["pd-balanced"][region]
            ):
                return None
        if 0 <= time.time() - data["fetched"] < FALLBACK_SECONDS:
            return data
    except (KeyError, TypeError):
        pass
    return None


def warn_stale(fetched):
    """Identify the age of rates served after a quota response."""
    stamp = datetime.fromtimestamp(fetched, UTC).strftime("%Y-%m-%d %H:%M UTC")
    print(
        f"Cloud Billing rate limit reached. Using cached prices from {stamp}.",
        file=sys.stderr,
    )


def price_list(cloud, refresh, *, needed=(), disk=True):
    """Resolve USD rates, preferring targeted SKU queries to a full catalog scan."""
    cached = None if refresh else cached_prices(CACHE, needed, disk)
    try:
        if needed:
            try:
                data = worker_prices(cloud, needed, refresh, disk, cached)
                if data is not None:
                    return data
            except ApiError as error:
                if error.status not in (403, 404):
                    raise
            except (FileNotFoundError, KeyError, ValueError, TypeError):
                # A new region, retired SKU or changed pricing format needs discovery.
                pass
        if cached and time.time() - cached["fetched"] < FRESH_SECONDS:
            return cached
        prices = totals(catalog(cloud))
    except ApiError as error:
        if error.status != 429:
            raise
        if not cached or time.time() - cached["fetched"] >= FALLBACK_SECONDS:
            raise
        print(str(error), file=sys.stderr)
        warn_stale(cached["fetched"])
        return cached
    if not any(prices[m] for m in SHAPES):
        raise ValueError("No complete USD rates found in the Compute Engine catalog")
    data = {"fetched": time.time(), "prices": prices}
    save_cache(CACHE, data)
    return data


def rate_model(model):
    """Use the Standard list rate as the estimate for Flex-start."""
    return "standard" if model == "FLEX_START" else model.lower()


def valid_rate(value):
    """Accept only finite, positive numeric catalog rates."""
    return type(value) in (float, int) and 0 < value < math.inf


def rate_note(model):
    return " (Standard rate)" if model == "FLEX_START" else ""


def hourly_label(row, model):
    """Keep plan and receipt estimates identical."""
    if "compute_usd_per_hour" not in row:
        return ""
    return f"${row['compute_usd_per_hour']:.5f}/h{rate_note(model)}"


def compare(cloud, kind, region=None, refresh=False, *, machine_type=None, accelerator=None, accelerator_count=None):
    """Compare Spot eligibility and hourly rates for the configured worker shape."""
    progress.stage("Checking Spot regions")
    if kind not in ("cpu", "gpu"):
        raise ValueError("Choose cpu or gpu.")
    options = getattr(cloud.settings, kind)
    if machine_type is None:
        machine_type = options.get("machine")
    if accelerator is None:
        accelerator = options.get("accelerator")
    req = Request(
        kind,
        "SPOT",
        MIN_SPOT_SECONDS,
        machine_type=machine_type,
        accelerator=accelerator,
        accelerator_count=accelerator_count if accelerator_count is not None else options.get("count", 1),
        nat=cloud.settings.nat,
    )
    regions = search_regions(cloud, kind, region)
    return placement(cloud, req, regions=regions, refresh=refresh)


def placement(cloud, req, *, regions=None, refresh=False):
    """Share eligible placements and ranking between previews, launches and Spot."""
    if req.zone:
        return plan(cloud, req)
    if regions is None:
        regions = search_regions(cloud, req.kind, req.region)
        # A pinned launch has no regional price choice. A Spot comparison
        # still requests both rates, even for a single region.
        if len(regions) == 1:
            report = plan(cloud, req, regions=regions)
            if req.kind == "cpu":
                latency.annotate(report["ranked"])
            return report

    if req.machine not in SHAPES or req.accelerator:
        report = plan(cloud, req, regions=regions)
        report["usd_per_hour"] = {r: {} for r in regions}
        latency.annotate(report["ranked"])
        return report

    with ThreadPoolExecutor(max_workers=1) as pool:
        needed = (
            {(req.machine, regions[0], model) for model in ("standard", "spot")}
            if len(regions) == 1
            else set()
        )
        prices = pool.submit(price_list, cloud, refresh, needed=needed, disk=False)
        report = plan(cloud, req, regions=regions)
        try:
            progress.stage("Looking up compute prices")
            data = prices.result()
            report["catalog_fetched_utc"] = datetime.fromtimestamp(
                data["fetched"], UTC
            ).isoformat(timespec="seconds")
            rates = data["prices"][req.machine]
            if not isinstance(rates, dict):
                raise TypeError("Invalid compute rates")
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
    # Stable sorting preserves the advisor's order for tied or missing rates.
    rows.sort(
        key=lambda row: (
            bool(req.prefer_ready_network and row["network"]["create"]),
            req.kind == "cpu" and row.get("latency_fallback", False),
            row.get("compute_usd_per_hour", math.inf),
            bool(req.data_region and req.data_region != row["region"]),
            req.kind == "gpu" and row.get("latency_fallback", False),
        )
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


def columns(rows, *, left):
    """Choose one layout for the entire table, including missing observations."""
    if not rows:
        return []
    keys = [k for k in rows[0] if any(row[k] for row in rows)]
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

    labels = {k: k for k in keys}
    shared = []
    for key in ("Forecast", "Obtainable"):
        if fits():
            break
        if key in keys and all(row[key] == rows[0][key] for row in rows):
            shared.append(f"{key}  {rows[0][key]}")
            keys.remove(key)
    if not fits():
        gap = " "
    if fits():
        return [
            line(labels),
            *map(line, rows),
            *(["  ·  ".join(shared)] if shared else []),
        ]
    keys = list(labels)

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
            row["zone"].rsplit("-", 1)[1] + (f" {row['obtainability']:.0%}" if row["obtainability"] is not None else " —")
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
                "SSH": latency.label(row),
                "Spot": money(spot),
                "Standard": money(standard),
                "Save": savings,
                "Obtainable by zone": detail,
            }
        )
    lines.extend(columns(data, left={"Region", "City", "Obtainable by zone"}))
    return "\n".join(lines)
