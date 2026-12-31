"""Compare every lease, verification and pin case against the Lean decision."""

import itertools
import json
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from vp.cache_fill import publish


def check():
    cases = []
    actual = []
    for flags in itertools.product((False, True), repeat=3):
        for pin in (None, "a", "b"):
            cases.append([flags[0], [flags[1], [flags[2], [pin, "a"]]]])
            actual.append(publish(*flags, pin, "a"))
    output = subprocess.check_output(
        ["lean", "--run", "Fill.lean"],
        cwd=ROOT / "lean",
        input=json.dumps(cases),
        text=True,
    )
    expected = json.loads(output)
    for case, got, want in zip(cases, actual, expected, strict=True):
        if got is not want:
            raise ValueError(f"{case}: Python {got}, Lean {want}")
    if sum(actual) != 2:
        raise ValueError("Expected both pinned and unpinned publication")
    print(f"{len(cases)} publication decisions agree")


if __name__ == "__main__":
    check()
