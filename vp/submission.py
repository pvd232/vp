"""Run one project entry point over the verified launch connection."""

import json
import re
import shlex
import subprocess
import sys
import time

from . import handoff
from .worker import PROJECT_NAME


def validate(argv):
    """Accept a checkout-relative Python file followed by literal arguments."""
    if (
        not isinstance(argv, (list, tuple))
        or not argv
        or any(not isinstance(arg, str) or "\0" in arg for arg in argv)
        or not re.fullmatch(r"(?:[\w][\w.-]*/)*[\w][\w.-]*\.py", argv[0])
    ):
        raise ValueError("--run requires a relative Python script inside the project")


# Only this fixed program reaches the remote shell. Neither gcloud's command
# line nor the launcher's logs should contain workload arguments or artifacts.
_RUN = """
import json, os, socket, sys
from pathlib import Path

name, project, argv = json.load(sys.stdin)
home = Path.home()
tools = home / "tools/vp"
if socket.gethostname().split(".")[0] != name:
    sys.exit(1)
if (tools / "launch-project").read_text().strip() != project:
    sys.exit(1)
root = home / "projects" / project
script = root / argv[0]
if root.resolve() != root or script.resolve() != script or not script.is_file():
    sys.exit(1)
os.chdir(root)
os.environ["PATH"] = f"{root}/.venv/bin:{home}/.local/bin:" + os.environ["PATH"]
stage = tools / "launch-stage"
if stage.exists():
    os.environ["VIPER_STAGING_BUCKET"] = stage.read_text().splitlines()[0]
python = ".venv/bin/python"
os.execv(python, [python, "-B", *argv])
"""


def execute(host, project_name, argv):
    """A failed or interrupted run leaves the worker available for recovery."""
    validate(argv)
    if not re.fullmatch(PROJECT_NAME, project_name):
        raise ValueError("Invalid submission project")
    vm, ssh, flags = host
    name = vm["name"]
    command = "exec /usr/bin/python3 -IB -c " + shlex.quote(_RUN)
    print(f"Running submitted workload on {name}", file=sys.stderr)
    result = subprocess.run(
        [*ssh, "--command=" + command, *flags],
        input=json.dumps([name, project_name, argv]).encode(),
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        check=False,
    )
    if result.returncode:
        raise RuntimeError(
            f"Workload or SSH failed on {name} (exit {result.returncode}). "
            "Automatic release skipped. Check the worker before retrying."
        )


def wait(path, lease, timeout=900):
    """The detached observer survives this bounded wait or client interruption."""
    deadline = time.monotonic() + timeout
    while True:
        record = json.loads(path.read_text())
        stage = record["handoff"]
        if record["lease"] != lease or not stage.get("submitted"):
            raise RuntimeError("Submission lease changed")
        if handoff.published(record):
            return {"save_id": stage["save_id"], "publication": stage["receipt"]}
        if "cpu_exit" in stage or time.monotonic() >= deadline:
            raise RuntimeError(
                f"Publication pending for {stage['operation']}. Inspect {path} "
                f"and retry with vp release {record['name']}"
            )
        time.sleep(5)
