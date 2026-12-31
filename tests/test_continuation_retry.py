"""Run the publisher's manual retry branch against a disposable durable queue."""

import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from vp import regional


class ContinuationRetry(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.operation = "a" * 32
        self.queue = self.root / ".viper/publications" / self.operation
        self.queue.mkdir(parents=True)
        self.status = self.queue / "operation.json"
        self.status.write_text("failed")
        self.attempts = self.queue / "attempts"
        # Simulate the two VIPER effects separately. Only a queue reset is allowed.
        (self.root / "viper.py").write_text("""
import sys
from types import SimpleNamespace
_offload = sys.modules[__name__]

def publication_member_path(path, member, *, write):
    assert write and path.name == "operation.json"
    return path.parent / member

def read_publication_status(path):
    return SimpleNamespace(status=path.read_text())

def start_publication_worker(root):
    raise AssertionError("Generic worker must not run in an untrusted checkout")

def retry_publication(path):
    with (path.parent / "attempts").open("a") as file:
        file.write("reset\\n")
    start_publication_worker(path.parents[3])
""")

    def retry(self, request, submitted="1"):
        script = regional.SCRIPT.read_text()
        start = script.index("if [[ ${VP_SUBMITTED:-0} == 1 && -n")
        end = script.index("\nfi\n", start) + 4
        return subprocess.run(
            [
                "bash",
                "-ec",
                'publisher=("$1"); root=$2; ' + script[start:end],
                "test",
                sys.executable,
                str(self.root),
            ],
            env={
                "VP_SUBMITTED": submitted,
                "VP_RETRY": request,
                "VP_OPERATION": self.operation,
                "PYTHONPATH": str(self.root),
            },
            cwd=self.root,
            check=False,
        ).returncode

    def test_same_request_survives_restart(self):
        for ident in ("b", "b", "c"):
            self.assertEqual(self.retry(ident * 32), 0)
        self.assertEqual(self.attempts.read_text(), "reset\nreset\n")

    def test_no_reset_without_manual_failure(self):
        self.assertEqual(self.retry(""), 0)
        self.assertEqual(self.retry("b" * 32, submitted="0"), 0)
        self.assertEqual(self.retry("../x"), 75)
        for ident, status in (("c", "pending"), ("d", "complete")):
            self.status.write_text(status)
            self.assertEqual(self.retry(ident * 32), 0)
        self.assertFalse(self.attempts.exists())
