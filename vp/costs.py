"""Incremental USD list-price estimates for one requested worker lifetime."""

import math
from dataclasses import dataclass

GIB = 1 << 30


@dataclass(frozen=True)
class Workload:
    """Read input once from a GCS location and optionally send public output.

    Output is public wire bytes before retries. Set egress_destination to
    "north-america" for Premium Tier before credits or supply an effective rate.
    Storage hours are live regional Standard residency,
    excluding VP's seven days of soft delete. Disk size excludes the boot disk.
    """

    location: str
    input_bytes: int
    output_bytes: int | None = None
    handoff: bool = False
    publisher_seconds: int | None = None
    workspace_disk_gib: int | None = None
    egress_destination: str | None = None
    storage_hours: float | None = None
    egress_usd_per_gib: float | None = None
    publisher_nat: bool = False
    publisher_ipv6: bool = False

    def __post_init__(self):
        if not isinstance(self.location, str) or type(self.handoff) is not bool:
            raise ValueError("Expected a GCS location and boolean handoff")
        for size in (
            self.input_bytes,
            self.output_bytes,
            self.workspace_disk_gib,
            self.publisher_seconds,
        ):
            if size is not None and (type(size) is not int or size < 0):
                raise ValueError(
                    "Expected nonnegative integer byte counts, disk size and seconds"
                )
        if self.input_bytes is None or self.workspace_disk_gib == 0:
            raise ValueError(
                "Expected input bytes and a positive disk size if supplied"
            )
        if type(self.publisher_nat) is not bool:
            raise ValueError("Expected boolean publisher_nat")
        if type(self.publisher_ipv6) is not bool or (
            self.publisher_ipv6 and self.publisher_nat
        ):
            raise ValueError("Expected a single publisher route")
        if (
            self.publisher_seconds is not None
            or self.publisher_nat
            or self.publisher_ipv6
        ) and not self.handoff:
            raise ValueError("Publisher settings require a handoff")
        for value in (self.storage_hours, self.egress_usd_per_gib):
            if value is not None and (
                type(value) not in (int, float) or not math.isfinite(value) or value < 0
            ):
                raise ValueError("Expected nonnegative finite hours and rates")


# https://cloud.google.com/storage/pricing (Standard, USD/GiB-month)
_STANDARD = {
    region: rate
    for rate, regions in (
        (
            0.020,
            (
                "africa-south1 asia-east1 asia-northeast2 asia-south1 asia-southeast1 "
                "europe-north1 europe-west1 europe-west4 us-central1 us-east1 us-east5 "
                "us-east7 us-south1 us-west1 us-west8"
            ),
        ),
        (0.021, "asia-southeast3 asia-southeast4 me-west1"),
        (
            0.023,
            (
                "asia-east2 asia-northeast1 asia-northeast3 asia-south2 asia-southeast2 "
                "australia-southeast1 australia-southeast2 europe-central2 europe-north2 "
                "europe-southwest1 europe-west2 europe-west3 europe-west8 europe-west9 "
                "europe-west12 me-central1 northamerica-northeast1 northamerica-northeast2 "
                "us-east4 us-west2 us-west3 us-west4"
            ),
        ),
        (0.025, "europe-west6 europe-west10"),
        (0.026, "northamerica-south1"),
        (0.030, "me-central2 southamerica-west1"),
        (0.035, "southamerica-east1"),
    )
    for region in regions.split()
}

# GCS to Google services, cents/GiB. Rows and columns in Google's order:
# Northern America, Europe, Asia, Indonesia, Oceania, Middle East, Latin America, Africa.
_TRANSFER = (
    (2, 5, 8, 10, 10, 11, 14, 11),
    (5, 2, 8, 10, 10, 11, 14, 11),
    (8, 8, 8, 10, 10, 11, 14, 11),
    (10, 10, 10, None, 8, 11, 14, 14),
    (10, 10, 10, 8, 8, 11, 14, 14),
    (11, 11, 11, 11, 11, 8, 14, 11),
    (14, 14, 14, 14, 14, 14, 14, 14),
    (11, 11, 11, 14, 14, 11, 14, None),
)
_AREAS = {
    "us": 0,
    "northamerica": 0,
    "eu": 1,
    "europe": 1,
    "asia": 2,
    "asia-southeast2": 3,
    "australia": 4,
    "me": 5,
    "northamerica-south1": 6,
    "southamerica": 6,
    "africa": 7,
}
# https://cloud.google.com/storage/docs/locations#location-dr
_DUAL = {
    "nam4": ("us-central1", "us-east1"),
    "eur4": ("europe-north1", "europe-west4"),
    "eur5": ("europe-west1", "europe-west2"),
    "eur7": ("europe-west2", "europe-west3"),
    "eur8": ("europe-west3", "europe-west6"),
    "asia1": ("asia-northeast1", "asia-northeast2"),
}


def _area(location):
    if location not in _STANDARD and location not in ("us", "eu", "asia"):
        return None
    return _AREAS.get(location, _AREAS.get(location.partition("-")[0]))


def input_transfer(location, region, size):
    """A multi-region is distinct from a region, even inside its footprint."""
    location = location.lower()
    if not size or location == region or region in _DUAL.get(location, ()):
        return 0.0
    source = _area(_DUAL[location][0] if location in _DUAL else location)
    dest = _area(region)
    if source is None or dest is None:
        return None
    cents = _TRANSFER[source][dest]
    return None if cents is None else size / GIB * cents / 100


def _egress(region, gib, work):
    # https://cloud.google.com/vpc/network-pricing#internet_data_transfer
    # North American destination, starting at the first paid tier. The account's
    # monthly SKU usage and any remaining free allowance are not observable here.
    if work.egress_usd_per_gib is not None:
        return gib * work.egress_usd_per_gib
    if work.egress_destination != "north-america":
        return None
    if region not in _STANDARD or region in ("asia-southeast4", "us-east7"):
        return None
    if region.startswith(("us-", "northamerica-")):
        first, second, last = 0.12, 0.11, 0.08
    elif region.startswith(("southamerica-", "australia-")) or region in (
        "asia-southeast2",
        "asia-northeast3",
        "me-central2",
    ):
        first, second, last = 0.19, 0.18, 0.15
    elif region.startswith(("africa-", "me-")):
        first, second, last = 0.15, 0.13, 0.11
    else:
        first, second, last = 0.12, 0.11, 0.085
    if region.startswith("asia-northeast"):
        second = first
    return (
        min(gib, 1024) * first
        + max(0, min(gib, 10240) - 1024) * second
        + max(0, gib - 10240) * last
    )


def publisher_machine(req):
    """Use the same continuation shape as regional.plan."""
    return "c4-standard-4" if req.machine.startswith("g4-") else "e2-standard-2"


def estimate(req, row, disk_rate, publisher_rate=None):
    """Quote known components, keeping missing prices distinct from free usage."""
    work = req.workload
    region = row["region"]
    hours = req.seconds / 3600
    rate = row.get("compute_usd_per_hour")
    output = None if work.output_bytes is None else work.output_bytes / GIB
    missing = []
    compute = None if rate is None else rate * max(60, req.seconds) / 3600
    disk = None
    if disk_rate is not None and not req.machine.startswith("g4-"):
        size = req.disk + (work.workspace_disk_gib or 0)
        disk = disk_rate * size * hours / 730
    if work.handoff and work.workspace_disk_gib is None:
        missing.append("workspace_disk_gib")

    # https://cloud.google.com/nat/pricing. Estimate one VM in the first 32,
    # one incremental IP only on creation. Google API traffic bypasses NAT.
    network = row["network"]
    private = network.get("private_google_access") or req.nat == "private"
    nat = 0.0 if private else hours * 0.0014
    ip = hours * 0.005 if network["create"] and not private else 0.0
    storage = egress = publisher = 0.0
    if output is None:
        missing.append("output_bytes")
        egress = None
        if work.handoff or work.storage_hours is not None:
            storage = None
    elif output:
        if work.handoff or not private:
            egress = _egress(region, output, work)
            if not work.handoff or work.publisher_nat:
                nat += output * 0.045
        else:
            # A private-only worker has no direct public route.
            egress = None
        if work.handoff or work.storage_hours is not None:
            # regional.provision sets a 604800-second soft-delete policy.
            duration = (work.storage_hours or 0) + (168 if work.handoff else 0)
            if work.storage_hours is None:
                missing.append("storage_hours")
            storage = (
                output * _STANDARD[region] * duration / 730
                if region in _STANDARD
                else None
            )
    if work.handoff:
        # Private Google Access skips gateway discovery. In that case we
        # cannot tell whether a NAT publisher needs an additional address.
        new_ip = not work.publisher_ipv6 and (
            not work.publisher_nat or network["create"]
        )
        unknown_ip = work.publisher_nat and private and not new_ip
        if work.publisher_seconds is None:
            publisher = None
            missing.append("publisher_seconds")
            if work.publisher_nat:
                missing.append("publisher_nat_hours")
            if new_ip or unknown_ip:
                missing.append("publisher_ip")
        elif work.publisher_seconds:
            publisher_hours = work.publisher_seconds / 3600
            if work.publisher_nat:
                nat += 0.0014 * publisher_hours
            if new_ip:
                ip += 0.005 * publisher_hours
            elif unknown_ip:
                missing.append("publisher_ip")
            publisher = (
                publisher_rate * max(60, work.publisher_seconds) / 3600
                if publisher_rate is not None
                else None
            )
            if work.workspace_disk_gib and disk is not None:
                disk += (
                    disk_rate
                    * work.workspace_disk_gib
                    * work.publisher_seconds
                    / (3600 * 730)
                )
        if work.publisher_seconds != 0:
            missing.append("publisher_disk")

    parts = {
        "compute": compute,
        "input_transfer": input_transfer(work.location, region, work.input_bytes),
        "disk": disk,
        "storage": storage,
        "nat": nat,
        "ip": ip,
        "egress": egress,
        "publisher": publisher,
    }
    row["cost_usd"] = (
        None if compute is None else sum(v for v in parts.values() if v is not None)
    )
    missing.extend(k for k, v in parts.items() if v is None)
    row["cost_breakdown"] = {**parts, "missing": missing}
