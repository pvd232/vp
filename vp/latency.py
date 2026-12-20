"""Recent SSH round trips on this client, with conservative regional interpolation."""

import json
import math
import os
import socket
import time
from pathlib import Path
from statistics import linear_regression, median
from tempfile import NamedTemporaryFile

from . import locations

LIMIT_MS = 100
TTL = 24 * 60 * 60


def _cache():
    return Path.home() / ".cache/vp/ssh-rtt-v1"


def record(region, samples, *, measured=None):
    """Keep one local median per region. A failed cache write cannot block SSH."""
    if region not in locations.REGIONS or not samples:
        return
    origin = locations.origin(False)
    if not origin:
        return
    try:
        directory = _cache()
        directory.mkdir(mode=0o700, parents=True, exist_ok=True)
        entry = {
            "client": socket.gethostname(),
            "origin": list(origin),
            "time": time.time() if measured is None else measured,
            "ms": median(samples),
        }
        with NamedTemporaryFile(mode="w", dir=directory, delete=False) as tmp:
            json.dump(entry, tmp)
        os.replace(tmp.name, directory / (region + ".json"))
    except OSError:
        pass


def _recent(origin):
    now = time.time()
    result = {}
    directory = _cache()
    if not directory.is_dir():
        return result
    for region in locations.REGIONS:
        path = directory / (region + ".json")
        try:
            entry = json.loads(path.read_text())
            ms = entry["ms"]
            if (
                entry["client"] == socket.gethostname()
                and entry["origin"] == list(origin)
                and 0 <= now - entry["time"] < TTL
                and type(ms) in (int, float)
                and math.isfinite(ms)
                and 0 < ms <= 2000
            ):
                result[region] = ms
        except (OSError, ValueError, KeyError, TypeError, OverflowError):
            continue
    return result


def fit(pairs):
    """Validate with one region held out at a time. Reject weak distance models."""
    if len({x for x, _ in pairs}) < 4:
        return None
    errors = []
    baseline = []
    for i, (x, y) in enumerate(pairs):
        xs, ys = zip(*(pairs[:i] + pairs[i + 1 :]), strict=True)
        slope, intercept = linear_regression(xs, ys)
        errors.append(abs(y - (intercept + slope * x)))
        baseline.append(abs(y - median(ys)))
    slope, intercept = linear_regression(*zip(*pairs, strict=True))
    if slope <= 0 or sum(errors) >= sum(baseline):
        return None
    return slope, intercept, max(errors)


def annotate(rows):
    """Direct readings win. Only interpolate within a sampled geography and range."""
    if not rows or not (origin := locations.origin(False)):
        return
    recent = _recent(origin)
    if not recent:
        return
    miles = {
        r: locations.miles(origin, place) for r, place in locations.REGIONS.items()
    }
    by_region = {}
    for row in rows:
        by_region.setdefault(row["region"], []).append(row)
    for region, candidates in by_region.items():
        if region in recent:
            value, margin, key = recent[region], 0, "ssh_rtt_ms"
        elif region in miles:
            area = region.split("-", 1)[0] + "-"
            pairs = [(miles[r], ms) for r, ms in recent.items() if r.startswith(area)]
            distance = miles[region]
            if not pairs or not min(pairs)[0] <= distance <= max(pairs)[0]:
                continue
            model = fit(pairs)
            if model is None:
                continue
            slope, intercept, margin = model
            value = slope * distance + intercept
            if value <= 0:
                continue
            key = "estimated_ssh_rtt_ms"
        else:
            continue
        for row in candidates:
            row[key] = round(value, 3)
            if value - margin > LIMIT_MS:
                row["latency_fallback"] = True


def label(row):
    """Keep predicted and measured round trips distinguishable."""
    if "ssh_rtt_ms" in row:
        text = f"{row['ssh_rtt_ms']:.1f} ms"
    elif "estimated_ssh_rtt_ms" in row:
        text = f"~{row['estimated_ssh_rtt_ms']:.0f} ms"
    else:
        return ""
    return text + (" fallback" if row.get("latency_fallback") else "")
