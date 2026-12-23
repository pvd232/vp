"""Read the Compute Engine GPU catalog for a single region."""

import json
from concurrent.futures import ThreadPoolExecutor
from urllib.parse import urlencode


def region_zones(cloud, region):
    info = cloud.call(f"/regions/{region}")
    return sorted({url.rsplit("/", 1)[-1] for url in info["zones"]})


def items(cloud, path):
    """Read every catalog page and reject incomplete responses."""
    url = path
    seen = set()
    while True:
        page = cloud.call(url)
        warning = page.get("warning", {}).get("code")
        if warning and warning != "NO_RESULTS_ON_PAGE":
            raise ValueError(f"Incomplete catalog for {path}: {warning}")
        yield from page.get("items", [])
        token = page.get("nextPageToken")
        if not token:
            return
        if token in seen:
            raise ValueError(f"Repeated page token for {path}")
        seen.add(token)
        url = path + "?" + urlencode({"pageToken": token})


def _types(cloud, zone):
    result = {}
    for item in items(cloud, f"/zones/{zone}/acceleratorTypes"):
        name = item["name"]
        # The same endpoint lists TPUs and virtual workstation variants.
        if name.startswith(("nvidia-", "amd-")) and not name.endswith("-vws"):
            result[name] = item.get("description") or name
    return result


def show(cloud, region, *, as_json=False):
    """Group GPU models by provider identifier and show all supporting zones."""
    zones = region_zones(cloud, region)
    models = {}
    with ThreadPoolExecutor(max_workers=8) as pool:
        catalogs = pool.map(lambda zone: _types(cloud, zone), zones)
        for zone, catalog in zip(zones, catalogs, strict=True):
            for name, description in catalog.items():
                row = models.setdefault(
                    name, {"name": name, "gpu": description, "zones": []}
                )
                row["zones"].append(zone)
    rows = sorted(models.values(), key=lambda row: (row["gpu"], row["name"]))
    if as_json:
        print(json.dumps(rows))
    elif rows:
        width = max(len(row["gpu"]) for row in rows)
        print(f"{'GPU':<{width}}  ZONES")
        for row in rows:
            print(f"{row['gpu']:<{width}}  {', '.join(row['zones'])}")
    else:
        print(f"No GPU types listed in {region}.")
    return 0
