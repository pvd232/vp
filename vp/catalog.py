"""Read regional Compute Engine catalogs. Inventory does not imply capacity."""

import json
from concurrent.futures import ThreadPoolExecutor

from . import gpus


def _cpu_types(cloud, zone):
    return {
        item["name"]: (item["guestCpus"], item["memoryMb"])
        for item in gpus.items(cloud, f"/zones/{zone}/machineTypes")
        if not item.get("accelerators")
    }


def _cpu_rows(cloud, region):
    zones = gpus.region_zones(cloud, region)
    models = {}
    with ThreadPoolExecutor(max_workers=8) as pool:
        catalogs = pool.map(lambda zone: _cpu_types(cloud, zone), zones)
        for zone, catalog in zip(zones, catalogs, strict=True):
            for name, (cpus, memory) in catalog.items():
                models.setdefault((name, cpus, memory), []).append(zone)
    return [
        {"name": name, "vcpus": cpus, "memory_mb": memory, "zones": supported}
        for (name, cpus, memory), supported in sorted(models.items())
    ]


def show(cloud, resource, region=None, *, as_json=False):
    """List a regional catalog or all available regions."""
    if resource not in {"region", "zone", "gpu", "cpu"}:
        raise ValueError(f"Unknown catalog: {resource}")
    if resource == "region":
        if region is not None:
            raise ValueError("Region list takes no region")
        names = sorted({item["name"] for item in gpus.items(cloud, "/regions")})
        rows = [{"name": name} for name in names]
    elif not region:
        raise ValueError(f"{resource} list requires a region")
    elif resource == "gpu":
        return gpus.show(cloud, region, as_json=as_json)
    elif resource == "zone":
        rows = [{"name": name} for name in gpus.region_zones(cloud, region)]
    else:
        rows = _cpu_rows(cloud, region)

    if as_json:
        print(json.dumps(rows))
    elif not rows:
        label = {"cpu": "CPU types", "zone": "zones", "region": "regions"}[resource]
        where = f" in {region}" if region else ""
        print(f"No {label} listed{where}.")
    elif resource == "cpu":
        width = max(7, max(len(row["name"]) for row in rows))
        print(f"{'MACHINE':<{width}}  VCPUS  MEMORY (MB)  ZONES")
        for row in rows:
            print(
                f"{row['name']:<{width}}  {row['vcpus']:>5}  "
                f"{row['memory_mb']:>11}  {', '.join(row['zones'])}"
            )
    else:
        for row in rows:
            print(row["name"])
    return 0
