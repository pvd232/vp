"""Replay RC-01 actions and canonical layer identities against Lean."""

import hashlib
import itertools
import json
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from vp import runtime


def check():
    cases = []
    actions = []
    for flags in itertools.product((False, True), repeat=3):
        supported, complete, access = flags
        for evidence in ("exact", "remote", "missing", "stale", "unknown"):
            cases.append([supported, [complete, [access, evidence]]])
            actions.append(runtime.resolve(*flags, evidence))

    layers = []
    keys = []
    for scope in ("a", "b"):
        for values in itertools.product((0, 1), repeat=7):
            # Vary each payload independently, including each Lean build.
            names = (
                "system",
                "tools",
                "python",
                "source",
                "inputs",
                "lean/app",
                "lean/viper",
            )
            payloads = {k: {"value": v} for k, v in zip(names, values, strict=True)}
            actual = runtime.keys(
                scope=scope,
                system=payloads["system"],
                tools=payloads["tools"],
                python=payloads["python"],
                lean={"app": payloads["lean/app"], "viper": payloads["lean/viper"]},
                sources=payloads["source"],
                inputs=payloads["inputs"],
            )
            if set(actual) != set(names):
                raise ValueError(f"Unexpected layer set: {list(actual)}")
            for name in names:
                layers.append([scope, [name, json.dumps(payloads[name])]])
                keys.append(actual[name])

    output = subprocess.check_output(
        ["lean", "--run", "Runtime.lean"],
        cwd=ROOT / "lean",
        input=json.dumps({"cases": cases, "layers": layers}),
        text=True,
    )
    result = json.loads(output)
    for case, got, expected in zip(cases, actions, result["actions"], strict=True):
        if got != expected:
            raise ValueError(f"{case}: Python {got}, Lean {expected}")
    for got, envelope in zip(keys, result["keys"], strict=True):
        envelope["inputs"] = json.loads(envelope["inputs"])
        canonical = json.dumps(envelope, sort_keys=True).encode()
        if got != hashlib.sha256(canonical).hexdigest():
            raise ValueError(f"Wrong key for {envelope}")
    print(f"{len(actions)} decisions and {len(keys)} layer keys agree")


if __name__ == "__main__":
    check()
