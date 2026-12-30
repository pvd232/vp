"""Best-effort regional SSH statistics. Never send cloud or machine identifiers."""

import json
import os
import threading
import time
from http.client import HTTPException
from pathlib import Path
from tempfile import NamedTemporaryFile
from urllib.request import urlopen

from . import locations

ENDPOINT = "https://vp-latency-495543090294.us-central1.run.app/v1"
CACHE = Path.home() / ".cache/vp/regional-rtt"
ERRORS = (OSError, HTTPException, ValueError, TypeError, OverflowError, RecursionError)


def source():
    if os.getenv("VP_TELEMETRY") == "0":
        return None
    point = locations.origin(False)
    if point:
        return min(locations.REGIONS, key=lambda r: locations.miles(point, locations.REGIONS[r]))


def publish(region, samples):
    """Called only by the detached, verified SSH sampler."""
    from statistics import median

    if region not in locations.REGIONS or not (start := source()):
        return
    ms = round(median(samples))
    if not 1 <= ms <= 2000:
        return
    data = json.dumps({"region": region, "ms": ms}).encode()
    try:
        with urlopen(f"{ENDPOINT}/{start}", data=data, timeout=4):
            pass
    except ERRORS:
        pass


def estimates(origin):
    if os.getenv("VP_TELEMETRY") == "0":
        return {}
    start = min(locations.REGIONS, key=lambda r: locations.miles(origin, locations.REGIONS[r]))
    path = CACHE / start
    try:
        if 0 <= time.time() - path.stat().st_mtime < 86400:
            values = json.loads(path.read_bytes())
            if isinstance(values, dict):
                return values
    except ERRORS:
        pass
    return {}


def _refresh(start):
    path = CACHE / start
    try:
        if path.exists() and 0 <= time.time() - path.stat().st_mtime < 3600:
            return
        with urlopen(f"{ENDPOINT}/{start}", timeout=4) as response:
            values = json.loads(response.read(8192))
        if not isinstance(values, dict):
            return
        CACHE.mkdir(parents=True, exist_ok=True, mode=0o700)
        with NamedTemporaryFile(dir=CACHE, delete=False, mode="w") as tmp:
            json.dump(values, tmp)
        os.replace(tmp.name, path)
    except ERRORS:
        pass


def refresh():
    if start := source():
        try:
            threading.Thread(target=_refresh, args=(start,), daemon=True).start()
        except (RuntimeError, OSError):
            pass
