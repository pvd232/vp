"""Compare the RC-05 production deletion gate with Lean at the retention boundary."""

import itertools
import json
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from vp.cache_retention import collect


def check():
    cases = []
    actual = []
    # Include zero, an ordinary retirement and an epoch beyond machine integers.
    epochs = (0, 1_800_000_000, 2**70)
    times = [(None, 2**70)]
    for t in epochs:
        times.extend((t, t + age) for age in (0, 2591999, 2592000, 2592001))
        if t:
            times.append((t, t - 1))
    for complete, owned, same, protected in itertools.product((False, True), repeat=4):
        for retired, now in times:
            cases.append(
                {
                    "complete": complete,
                    "owned": owned,
                    "sameGeneration": same,
                    "referenced": protected,
                    "retiredAt": retired,
                    "now": now,
                }
            )
            actual.append(collect(complete, owned, same, protected, retired, now))
    output = subprocess.check_output(
        ["lean", "--run", "Retention.lean"],
        cwd=ROOT / "lean",
        input=json.dumps(cases),
        text=True,
    )
    for case, got, want in zip(cases, actual, json.loads(output), strict=True):
        if got is not want:
            raise ValueError(f"{case}: Python {got}, Lean {want}")
    if sum(actual) != 2 * len(epochs):
        raise ValueError("Expected acceptance only at and after day 30 for each epoch")
    print(f"{len(cases)} retention decisions agree ({sum(actual)} eligible)")


if __name__ == "__main__":
    check()
