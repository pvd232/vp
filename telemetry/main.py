"""Cloud Run receiver. One aggregate per coarse origin with bounded route history."""

import json
import time

from flask import Flask, abort, request
from google.cloud import firestore

from vp.locations import REGIONS

app = Flask(__name__)
app.config["MAX_CONTENT_LENGTH"] = 256
db = firestore.Client(database="vp-latency")


@firestore.transactional
def update(transaction, doc, region, ms):
    routes = doc.get(transaction=transaction).to_dict() or {}
    now = time.time()
    previous = routes.get(region)
    if previous and now - previous["time"] < 30 * 86400:
        weight = min(63, previous["weight"] * 2 ** ((previous["time"] - now) / 604800))
        ms = (weight * previous["ms"] + ms) / (weight + 1)
    else:
        weight = 0
    routes[region] = {"ms": ms, "time": now, "weight": weight + 1}
    transaction.set(doc, routes)


@app.route("/v1/<origin>", methods=["GET", "POST"])
def route(origin):
    if origin not in REGIONS:
        abort(404)
    doc = db.collection("origins").document(origin)
    if request.method == "POST":
        try:
            payload = json.loads(request.get_data())
        except ValueError:
            abort(400)
        if not isinstance(payload, dict) or set(payload) != {"region", "ms"}:
            abort(400)
        region, ms = payload["region"], payload["ms"]
        if not isinstance(region, str) or region not in REGIONS or type(ms) is not int or not 1 <= ms <= 2000:
            abort(400)
        update(db.transaction(), doc, region, ms)
        return "", 204
    routes = doc.get().to_dict() or {}
    return {
        region: round(row["ms"]) for region, row in routes.items()
        if time.time() - row["time"] < 30 * 86400
    }
