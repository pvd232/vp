"""Replay the RC-02 access boundary against the Lean policy."""

import itertools
import json
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from tests.test_cache_storage import NAME, POLICY, SCOPE, ZONE, Storage
from vp.cache_storage import REQUIRED, authorize, ensure


def observations():
    # All subsets of the required grants, then each forbidden addition.
    for n in range(len(REQUIRED) + 1):
        yield from map(set, itertools.combinations(REQUIRED, n))
    for grant in itertools.product(
        ("worker", "builder", "publisher"),
        ("candidate", "committed", "control"),
        ("get", "create", "delete", "update"),
    ):
        if grant not in REQUIRED:
            yield REQUIRED | {grant}
    yield REQUIRED | {("unknown", "committed", "get")}


def admitted(scope, privacy, bindings, seen):
    """Run the same matrix through the real adapter with simulated provider responses."""
    cloud = Storage()
    ensure(cloud, POLICY, ZONE, SCOPE, create=True)
    if not scope:
        cloud.info["location"] = "US"
    if not privacy:
        cloud.info["iamConfiguration"] = {}
    if not bindings:
        cloud.bindings[0]["members"].append("allUsers")
    cloud.grants = seen
    try:
        return ensure(cloud, POLICY, ZONE, SCOPE) == NAME
    except ValueError:
        return False


def check():
    cases = []
    actual = []
    for scope, privacy, bindings in itertools.product((False, True), repeat=3):
        for seen in observations():
            grants = [[role, [area, op]] for role, area, op in sorted(seen)]
            cases.append([scope, [privacy, [bindings, grants]]])
            decision = authorize(scope, privacy, bindings, seen)
            actual.append(decision)
            # Unknown principals must be rejected at the policy boundary. The
            # provider probes only the three principals declared by the caller.
            known = all(role != "unknown" for role, _, _ in seen)
            if known and admitted(scope, privacy, bindings, seen) != decision:
                raise ValueError(f"Storage adapter disagrees for {cases[-1]}")
    output = subprocess.check_output(
        ["lean", "--run", "Storage.lean"],
        cwd=ROOT / "lean",
        input=json.dumps(cases),
        text=True,
    )
    for case, got, expected in zip(cases, actual, json.loads(output), strict=True):
        if got is not expected:
            raise ValueError(f"{case}: Python {got}, Lean {expected}")
    if sum(actual) != 1:
        raise ValueError("Expected exactly one permitted configuration")
    print(f"{len(cases)} storage policy decisions agree")


if __name__ == "__main__":
    check()
