"""Regional landmarks for placement previews. All coordinates are approximate."""

import math
import os
import re
from pathlib import Path

from . import metadata

# Compute Engine's published localities, rounded to city or county centers.
# https://cloud.google.com/compute/docs/regions-zones
REGIONS = {
    "africa-south1": ("Johannesburg", -26.20, 28.05),
    "asia-east1": ("Changhua County, Taiwan", 24.08, 120.54),
    "asia-east2": ("Hong Kong", 22.32, 114.17),
    "asia-northeast1": ("Tokyo", 35.68, 139.69),
    "asia-northeast2": ("Osaka", 34.69, 135.50),
    "asia-northeast3": ("Seoul", 37.57, 126.98),
    "asia-south1": ("Mumbai", 19.08, 72.88),
    "asia-south2": ("Delhi", 28.61, 77.21),
    "asia-southeast1": ("Jurong West, Singapore", 1.34, 103.70),
    "asia-southeast2": ("Jakarta", -6.21, 106.85),
    "asia-southeast3": ("Bangkok", 13.76, 100.50),
    "australia-southeast1": ("Sydney", -33.87, 151.21),
    "australia-southeast2": ("Melbourne", -37.81, 144.96),
    "europe-central2": ("Warsaw", 52.23, 21.01),
    "europe-north1": ("Hamina", 60.57, 27.20),
    "europe-north2": ("Stockholm", 59.33, 18.07),
    "europe-southwest1": ("Madrid", 40.42, -3.70),
    "europe-west1": ("St. Ghislain", 50.45, 3.82),
    "europe-west2": ("London", 51.51, -0.13),
    "europe-west3": ("Frankfurt", 50.11, 8.68),
    "europe-west4": ("Eemshaven", 53.44, 6.84),
    "europe-west6": ("Zurich", 47.38, 8.54),
    "europe-west8": ("Milan", 45.46, 9.19),
    "europe-west9": ("Paris", 48.86, 2.35),
    "europe-west10": ("Berlin", 52.52, 13.41),
    "europe-west12": ("Turin", 45.07, 7.69),
    "me-central1": ("Doha", 25.29, 51.53),
    "me-central2": ("Dammam", 26.42, 50.09),
    "me-west1": ("Tel Aviv", 32.09, 34.78),
    "northamerica-northeast1": ("Montréal, QC", 45.50, -73.57),
    "northamerica-northeast2": ("Toronto, ON", 43.65, -79.38),
    "northamerica-south1": ("Querétaro", 20.59, -100.39),
    "southamerica-east1": ("Osasco, Brazil", -23.53, -46.79),
    "southamerica-west1": ("Santiago, Chile", -33.45, -70.67),
    "us-central1": ("Council Bluffs, IA", 41.26, -95.86),
    "us-east1": ("Moncks Corner, SC", 33.20, -80.01),
    "us-east4": ("Ashburn, VA", 39.03, -77.47),
    "us-east5": ("Columbus, OH", 39.96, -83.00),
    "us-south1": ("Dallas, TX", 32.78, -96.80),
    "us-west1": ("The Dalles, OR", 45.59, -121.18),
    "us-west2": ("Los Angeles, CA", 34.05, -118.24),
    "us-west3": ("Salt Lake City, UT", 40.76, -111.89),
    "us-west4": ("Las Vegas, NV", 36.17, -115.14),
}


def _timezone():
    """Use the local clock's named zone, never guess from a UTC offset."""
    if "TZ" in os.environ:
        return os.environ["TZ"].removeprefix(":").split("zoneinfo/")[-1]
    zone = str(Path("/etc/localtime").resolve()).partition("/zoneinfo/")[2]
    return zone or Path("/etc/timezone").read_text().strip()


def _point(zone, table):
    """Read the IANA reference point in signed degrees, minutes and optional seconds."""

    def degrees(value, width):
        sign = -1 if value[0] == "-" else 1
        digits = value[1:]
        minutes = int(digits[width : width + 2])
        seconds = int(digits[width + 2 :] or 0)
        if minutes >= 60 or seconds >= 60:
            raise ValueError("Invalid time zone coordinates")
        return sign * (int(digits[:width]) + minutes / 60 + seconds / 3600)

    for line in table.splitlines():
        fields = line.split("\t")
        if len(fields) < 3 or fields[2] != zone or line.startswith("#"):
            continue
        match = re.fullmatch(
            r"([+-][0-9]{4}(?:[0-9]{2})?)([+-][0-9]{5}(?:[0-9]{2})?)", fields[1]
        )
        if match and len(match[1]) + 1 == len(match[2]):
            lat, lon = degrees(match[1], 2), degrees(match[2], 3)
            if abs(lat) <= 90 and abs(lon) <= 180:
                return zone.rsplit("/", 1)[-1].replace("_", " "), lat, lon
    return None


def origin(worker):
    try:
        if worker:
            zone = metadata.read("instance/zone")[0].rsplit("/", 1)[-1]
            return REGIONS.get(zone.rsplit("-", 1)[0])
        zone = _timezone()
        if "/" in zone:
            return _point(zone, Path("/usr/share/zoneinfo/zone.tab").read_text())
    except (OSError, ValueError, RuntimeError):
        pass
    return None


def miles(origin, destination):
    """Great-circle distance between two landmarks in statute miles."""
    lat, lon = map(math.radians, origin[1:])
    other, east = map(math.radians, destination[1:])
    h = (
        math.sin((other - lat) / 2) ** 2
        + math.cos(lat) * math.cos(other) * math.sin((east - lon) / 2) ** 2
    )
    return round(2 * 3958.76 * math.asin(min(1.0, math.sqrt(h))))


def annotate(report, *, worker):
    """Add context to the finished ranking without modifying placement decisions."""
    if not report.get("ranked"):
        return report
    start = origin(worker)
    rows = []
    for row in report["ranked"]:
        item = row.copy()
        region = row.get("region") or row.get("zone", "").rsplit("-", 1)[0]
        if place := REGIONS.get(region):
            item["city"] = place[0]
            if start:
                item["distance_miles"] = miles(start, place)
        rows.append(item)
    result = dict(report, ranked=rows)
    if start and any("distance_miles" in row for row in rows):
        result["distance_origin"] = {
            "city": start[0],
            "source": "worker" if worker else "time_zone",
        }
    return result


def heading(report):
    if origin := report.get("distance_origin"):
        source = "worker" if origin["source"] == "worker" else "time zone"
        return f"  ·  distance from {origin['city']} ({source})"
    return ""


def label(row):
    city = row.get("city", "")
    if "distance_miles" in row:
        return f"{city}  ~{row['distance_miles']:,} mi"
    return city
