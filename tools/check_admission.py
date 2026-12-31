"""Replay the production lease gate across every regional layer subset."""

import itertools
import json
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from vp.cache_fill import LAYERS
from vp.cache_launch import admissible


def check():
    # Include incomplete requirements to test that no image can bypass admission.
    names = sorted(LAYERS)
    subsets = [
        subset
        for size in range(len(names) + 1)
        for subset in itertools.combinations(names, size)
    ]
    cases = []
    actual = []
    for isolated, region, boot in itertools.product((False, True), repeat=3):
        for required, available in itertools.product(subsets, repeat=2):
            cases.append(
                {
                    "isolated": isolated,
                    "sameRegion": region,
                    "bootMatches": boot,
                    "required": required,
                    "available": available,
                }
            )
            actual.append(admissible(isolated, region, boot, required, available))
    output = subprocess.check_output(
        ["lean", "--run", "Admission.lean"],
        cwd=ROOT / "lean",
        input=json.dumps(cases),
        text=True,
    )
    expected = json.loads(output)
    for case, got, want in zip(cases, actual, expected, strict=True):
        if got is not want:
            raise ValueError(f"{case}: Python {got}, Lean {want}")
    if sum(actual) != 4:
        raise ValueError("Expected only the four combinations of optional Lean layers")
    print(f"{len(cases)} admission decisions agree")


if __name__ == "__main__":
    check()
