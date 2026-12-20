"""Run ordinary project saves before the provider deletes this worker."""

import subprocess
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if not __package__:
    sys.path.insert(0, str(ROOT))

from vp import leases, lifecycle, metadata
from vp.cloud import Cloud


def current_lease():
    """Resolve this boot's deadline again after a stop or duration update."""
    ident, _ = metadata.read("instance/id")
    for vm in lifecycle.inventory(Cloud()):
        if str(vm["id"]) == ident and vm["status"] == "RUNNING":
            duration = int(vm["scheduling"]["maxRunDuration"]["seconds"])
            return ident, leases.deadline(vm), duration
    raise RuntimeError("Cannot find this running worker in the vp inventory")


def schedule(ident, deadline, duration):
    """Count back from the absolute cutoff so one save cannot shift the next."""
    # Check on service start, then on fixed five-minute boundaries. Reserve
    # a final minute so a normal lease expiry also captures recent edits.
    boot = deadline - duration
    first = max(0, int(time.time() - boot) // 300)
    slots = range(boot + first * 300, deadline - 60, 300)
    for due in (*slots, deadline - 60):
        if due < deadline - 60 and time.time() >= deadline - 60:
            continue
        while (delay := due - time.time()) > 0:
            time.sleep(min(delay, 60))
        remaining = deadline - time.time()
        if remaining <= 0:
            return
        print("Checking for changes", flush=True)
        try:
            subprocess.run(
                [
                    sys.executable,
                    "-IBu",
                    ROOT / "vp/preempt.py",
                    "--checkpoint",
                    ident,
                ],
                check=True,
                timeout=min(180, remaining),
            )
        except (OSError, subprocess.SubprocessError) as error:
            print(f"Save failed · {error}", file=sys.stderr)


if __name__ == "__main__":
    schedule(*current_lease())
