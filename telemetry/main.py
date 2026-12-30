"""Cloud Run receiver. One aggregate per coarse origin with bounded route history."""

import json
import threading
import time

from flask import Flask, abort, request
from google.cloud import firestore

from vp.locations import REGIONS

app = Flask(__name__)
app.config["MAX_CONTENT_LENGTH"] = 256
db = firestore.Client(database="vp-latency")


# Bound Firestore traffic even when a client retries aggressively. Keys are
# validated regions only. No user or IP identifiers are persisted.
limits = {}
lock = threading.Lock()


def admit(key, maximum):
    minute = int(time.monotonic() // 60)
    with lock:
        period, count = limits.get(key, (minute, 0))
        if period != minute:
            count = 0
        if count >= maximum:
            abort(429)
        limits[key] = minute, count + 1


@firestore.transactional
def update(transaction, doc, region, ms):
    routes = doc.get(transaction=transaction).to_dict() or {}
    now = time.time()
    previous = routes.get(region)
    count = 1
    if previous and now - previous["time"] < 30 * 86400:
        count = min(64, previous["count"] + 1)
        weight = min(63, previous["weight"] * 2 ** ((previous["time"] - now) / 604800))
        ms = (weight * previous["ms"] + ms) / (weight + 1)
    else:
        weight = 0
    routes[region] = {"ms": ms, "time": now, "weight": weight + 1, "count": count}
    transaction.set(doc, routes)


@app.route("/v1/<origin>", methods=["GET", "POST"])
def route(origin):
    if origin not in REGIONS:
        abort(404)
    doc = db.collection("origins").document(origin)
    if request.method == "POST":
        try:
            payload = json.loads(request.get_data())
        except (ValueError, RecursionError):
            abort(400)
        if not isinstance(payload, dict) or set(payload) != {"region", "ms"}:
            abort(400)
        region, ms = payload["region"], payload["ms"]
        if (
            not isinstance(region, str)
            or region not in REGIONS
            or type(ms) is not int
            or not 1 <= ms <= 2000
        ):
            abort(400)
        admit((origin, region), 6)
        admit("writes", 60)
        update(db.transaction(), doc, region, ms)
        return "", 204
    admit("reads", 300)
    routes = doc.get().to_dict() or {}
    return {
        region: round(row["ms"])
        for region, row in routes.items()
        if row["count"] >= 3 and time.time() - row["time"] < 30 * 86400
    }
