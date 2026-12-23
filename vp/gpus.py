"""Read the Compute Engine GPU catalog for a single region."""

import json
from concurrent.futures import ThreadPoolExecutor
from urllib.parse import urlencode


def _types(cloud, zone):
    path = f"/zones/{zone}/acceleratorTypes"
    url = path
    seen = set()
    result = {}
    while True:
        page = cloud.call(url)
        warning = page.get("warning", {}).get("code")
        if warning and warning != "NO_RESULTS_ON_PAGE":
            raise ValueError(f"Incomplete accelerator catalog for {zone}: {warning}")
        for item in page.get("items", []):
            name = item["name"]
            # The same endpoint lists TPUs and virtual workstation variants.
            if name.startswith(("nvidia-", "amd-")) and not name.endswith("-vws"):
                result[name] = item.get("description") or name
        token = page.get("nextPageToken")
        if not token:
            return result
        if token in seen:
            raise ValueError(f"Repeated accelerator page token for {zone}")
        seen.add(token)
        url = path + "?" + urlencode({"pageToken": token})


def show(cloud, region, *, as_json=False):
    """Group GPU models by provider identifier and show all supporting zones."""
    info = cloud.call(f"/regions/{region}")
    zones = sorted({url.rsplit("/", 1)[-1] for url in info["zones"]})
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
