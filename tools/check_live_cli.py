"""Run a read-only CLI acceptance matrix with independent command outcomes.

Run from a representative project checkout. Select a saved profile on the
launch computer, or omit --account to exercise a VM's attached identity.
The matrix never creates, deletes, stops, renews, or changes permissions.
Lifecycle mutations belong in a separate disposable-worker acceptance run.
"""

import argparse
import json
import shlex
import subprocess
import time
from concurrent.futures import ThreadPoolExecutor


def cases(cpu_region, gpu_region, cpu, gpu):
    """Yield read-only and preview cases for each supported command family."""
    yield from (
        "account list", "account current", "project list", "project current",
        "doctor --json", "doctor gcp --json", "doctor git --push --json",
        "doctor network --json", "doctor image --json", "doctor viper --json",
        "init --plan --json", "init --worker --plan --json",
        "init --owner --plan --json", "init --admin --plan --json",
        "access owner --plan --json", "access worker --plan --json",
        "tunnel list", "target list --json", "access list --json", "region list --json", "status --json", "status cpu --json", "status gpu --json",
        "time --json", "time cpu gpu --json", "cost --json",
        "cost cpu gpu --duration 30m --json", "cost --duration 1d --json",
        "bucket list --json", "bucket inspect --json", "bucket create --plan --json",
        "bucket update --plan --json", "image list --json",
        "image inspect . --json", "image inspect . --cuda --json",
        "image inspect . --with-tunnel --json",
        "image build . --plan", "image build . --with-tunnel --plan",
        "image prune --plan", "nat list --json", "nat setup --plan --json",
        "restore list --all --json", "restore list --json", "restore --plan --json",
        "save --plan",
    )
    for role, region in (("cpu", cpu_region), ("gpu", gpu_region)):
        yield f"{role} list {region} --json"
        yield f"zone list {region} --json"
        for mode, duration in (("spot", "1h"), ("standard", "30m")):
            yield f"{role} --bare --{mode} --region {region} --duration {duration} --ssh --plan --json"
        yield f"{role} . --standard --region {region} --duration 30m --ssh --plan --json"
        yield f"{role} . --restore --standard --region {region} --duration 30m --ssh --plan --json"
        yield f"{role} . --scp README.md --standard --region {region} --duration 30m --ssh --plan --json"
        yield f"{role} --bare --standard --region {region} --duration 30m --nat existing --ssh --plan --json"
        yield f"spot {role} --region {region} --json"
        yield f"nat inspect {region} --json"
    yield f"gpu --bare --flex --wait 90s --region {gpu_region} --duration 1h --ssh --plan --json"
    yield f"cpu --bare --machine e2-standard-8 --standard --region {cpu_region} --duration 30m --ssh --plan --json"
    for target in (cpu, gpu):
        if target:
            yield f"status {target} --json"
            yield f"time {target} --json"
            yield f"cost {target} --duration 30m --json"
            yield f"renew {target} --duration 2h --plan"
            yield f"save {target} --plan"
            yield f"scp README.md {target}: --plan"
            yield f"scp {target}:README.md /tmp/vp-audit-download --plan"
    if cpu and gpu:
        yield f"scp {cpu}:README.md {gpu}: --plan"
        yield f"scp {gpu}:README.md {cpu}: --plan"


def run(prefix, command, timeout):
    started = time.monotonic()
    try:
        result = subprocess.run(
            [*prefix, *shlex.split(command)], stdin=subprocess.DEVNULL,
            capture_output=True, text=True, errors="replace", timeout=timeout, check=False,
        )
    except subprocess.TimeoutExpired:
        return {"command": command, "exit": None, "outcome": "timeout",
                "seconds": round(time.monotonic() - started, 3)}
    # Preserve diagnostics locally. Never write access tokens or secret contents;
    # the selected commands only request inventory, checks and previews.
    diagnostics = []
    if shlex.split(command)[0] in {"doctor", "init"}:
        try:
            diagnostics = [row for row in json.loads(result.stdout).get("checks", [])
                           if row.get("status") != "ok"]
        except (ValueError, AttributeError):
            pass
    return {"command": command, "exit": result.returncode,
            "outcome": "ok" if not result.returncode else "failed",
            "seconds": round(time.monotonic() - started, 3),
            "stderr": result.stderr[-1500:], "diagnostics": diagnostics}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--cli", default="vp", help="CLI invocation")
    parser.add_argument("--account")
    parser.add_argument("--cpu-region", default="us-west4")
    parser.add_argument("--gpu-region", default="asia-east1")
    parser.add_argument("--cpu", help="Exact CPU worker name")
    parser.add_argument("--gpu", help="Exact GPU worker name")
    parser.add_argument("--jobs", type=int, default=3)
    parser.add_argument("--timeout", type=int, default=120)
    args = parser.parse_args()
    prefix = shlex.split(args.cli)
    if args.account:
        prefix += ["--account", args.account]
    commands = list(dict.fromkeys(cases(
        args.cpu_region, args.gpu_region, args.cpu, args.gpu)))
    with ThreadPoolExecutor(max_workers=args.jobs) as pool:
        for row in pool.map(lambda cmd: run(prefix, cmd, args.timeout), commands):
            print(json.dumps(row), flush=True)


if __name__ == "__main__":
    main()
