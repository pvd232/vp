"""Replay all decoded RC-06 policy states against production lease records."""

import itertools
import json
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from vp import handoff


def lease(case):
    """Independently encode each model flag in a lease or publisher field."""
    stage = {
        "submitted": case["submitted"],
        "save_id": "a" * 12 if case["recovery"] else "",
        "operation": "b" * 32 if case["sealed"] else "",
        "repository": "owner/data",
        "cpu_exit": 0 if case["exitedCleanly"] else 1,
    }
    if not case["nonempty"]:
        stage["empty_save"] = "a" * 12
    stage["receipt"] = {
        "operation": stage["operation"] if case["sameOperation"] else "c" * 32,
        "repository": "owner/data" if case["sameRepository"] else "owner/other",
        "copies": 1 if case["receipt"] else 0,
        "commit": "d" * 40,
        "manifest": "e" * 64,
        "proof": "f" * 64,
    }
    return {
        "status": "released" if case["released"] else "allocated",
        "handoff": stage,
    }


def check():
    fields = (
        "submitted",
        "nonempty",
        "recovery",
        "sealed",
        "released",
        "exitedCleanly",
        "receipt",
        "sameOperation",
        "sameRepository",
    )
    cases = [
        dict(zip(fields, bits, strict=True))
        for bits in itertools.product((False, True), repeat=len(fields))
    ]
    result = subprocess.check_output(
        ["lean", "--run", "Handoff.lean"],
        cwd=ROOT / "lean",
        input=json.dumps(cases),
        text=True,
    )
    releases = publications = 0
    for case, decision in zip(cases, json.loads(result), strict=True):
        record = lease(case)
        release = handoff.admitted(record["handoff"])
        publish = handoff.published(record)
        if decision != [release, publish]:
            raise ValueError(f"{case}: Python {[release, publish]}, Lean {decision}")
        releases += release
        publications += publish
    if (releases, publications) != (32, 1):
        raise ValueError("Unexpected number of reachable handoff decisions")
    print(
        f"{len(cases)} handoff cases agree ({releases} releases, {publications} publication)"
    )


if __name__ == "__main__":
    check()
