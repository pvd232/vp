"""Recent SSH round trips on this client, with conservative regional interpolation."""

import fcntl
import json
import os
import socket
import time
from pathlib import Path
from statistics import linear_regression, median
from tempfile import NamedTemporaryFile

from . import locations

TTL = 30 * 86400
HALF_LIFE = 7 * 86400
MAX_HISTORY = 64


def _cache():
    return Path.home() / ".cache/vp/ssh-rtt-v1"


def _valid_ms(ms):
    return type(ms) in (int, float) and 0 < ms <= 2000


def _history(path, now):
    try:
        entries = json.loads(path.read_text())
    except (OSError, ValueError):
        return []
    # The original cache stored a single session per destination.
    if not isinstance(entries, list):
        entries = [entries]
    return [
        entry
        for entry in entries
        if isinstance(entry, dict)
        and isinstance(entry.get("client"), str)
        and isinstance(entry.get("origin"), list)
        and type(entry.get("time")) in (int, float)
        and now - TTL < entry["time"] <= now
        and _valid_ms(entry.get("ms"))
    ]


def record(region, samples, *, measured=None):
    """Persist one median per SSH session, best effort."""
    if region not in locations.REGIONS or not samples:
        return
    origin = locations.origin(False)
    if not origin:
        return
    now = time.time()
    measured = now if measured is None else measured
    if type(measured) not in (int, float) or not now - TTL < measured <= now:
        return
    valid = [ms for ms in samples if _valid_ms(ms)]
    if not valid:
        return
    try:
        client = socket.gethostname()
        origin = list(origin)
        directory = _cache()
        directory.mkdir(mode=0o700, parents=True, exist_ok=True)
        path = directory / (region + ".json")
        with path.with_suffix(".lock").open("a") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            local, others = [], []
            for entry in _history(path, time.time()):
                if entry["client"] == client and entry["origin"] == origin:
                    local.append(entry)
                else:
                    others.append(entry)
            local.append(
                {
                    "client": client,
                    "origin": origin,
                    "time": measured,
                    "ms": median(valid),
                }
            )
            local.sort(key=lambda entry: entry["time"])
            with NamedTemporaryFile(mode="w", dir=directory, delete=False) as tmp:
                json.dump(others + local[-MAX_HISTORY:], tmp)
            os.replace(tmp.name, path)
    except OSError:
        pass


def _recent(origin):
    now = time.time()
    result = {}
    directory = _cache()
    if not directory.is_dir():
        return result
    try:
        client = socket.gethostname()
    except OSError:
        return result
    origin = list(origin)
    for region in locations.REGIONS:
        total = weights = 0.0
        for entry in _history(directory / (region + ".json"), now):
            if entry["client"] == client and entry["origin"] == origin:
                weight = 2 ** ((entry["time"] - now) / HALF_LIFE)
                total += weight * entry["ms"]
                weights += weight
        if weights:
            result[region] = total / weights
    return result


def shared_estimates(origin):
    """Return cached destination region to RTT (ms) estimates for this origin."""
    return {}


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
    return slope, intercept


def annotate(rows):
    """Direct readings win. Only interpolate within a sampled geography and range."""
    if not rows or not (origin := locations.origin(False)):
        return
    recent = _recent(origin)
    shared = shared_estimates(origin)
    if not recent and not shared:
        return
    miles = {
        r: locations.miles(origin, place) for r, place in locations.REGIONS.items()
    }
    by_region = {}
    for row in rows:
        by_region.setdefault(row["region"], []).append(row)
    for region, candidates in by_region.items():
        if region in recent:
            value, key = recent[region], "ssh_rtt_ms"
        elif region in miles and _valid_ms(shared.get(region)):
            value, key = shared[region], "estimated_ssh_rtt_ms"
        elif region in miles:
            area = region.split("-", 1)[0] + "-"
            pairs = [(miles[r], ms) for r, ms in recent.items() if r.startswith(area)]
            distance = miles[region]
            if not pairs or not min(pairs)[0] <= distance <= max(pairs)[0]:
                continue
            model = fit(pairs)
            if model is None:
                continue
            slope, intercept = model
            value = slope * distance + intercept
            if value <= 0:
                continue
            key = "estimated_ssh_rtt_ms"
        else:
            continue
        for row in candidates:
            row[key] = round(value, 3)


def label(row):
    """Keep predicted and measured round trips distinguishable."""
    if "ssh_rtt_ms" in row:
        text = f"{row['ssh_rtt_ms']:.1f} ms"
    elif "estimated_ssh_rtt_ms" in row:
        text = f"~{row['estimated_ssh_rtt_ms']:.0f} ms"
    else:
        return ""
    return text
