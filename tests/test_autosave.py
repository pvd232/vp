"""Exercise the VM clock and the actual save command without renting workers."""

import io
import subprocess
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest.mock import patch

from dgcloud import autosave


class Autosave(unittest.TestCase):
    def setUp(self):
        root = self.enterContext(tempfile.TemporaryDirectory())
        self.enterContext(patch.object(autosave, "ROOT", Path(root)))
        self.enterContext(redirect_stdout(io.StringIO()))
        self.errors = self.enterContext(redirect_stderr(io.StringIO()))
        self.now = 1000
        self.attempts = []
        self.clock = self.enterContext(patch.object(autosave, "time"))
        self.clock.time.side_effect = lambda: self.now
        self.clock.sleep.side_effect = self.advance
        self.command = self.enterContext(patch.object(autosave.subprocess, "run"))
        self.command.side_effect = self.save

    def advance(self, delay):
        self.assertGreater(delay, 0)
        self.now += delay

    def save(self, argv, *, check, timeout):
        self.assertEqual(
            argv,
            [
                autosave.sys.executable,
                "-IBu",
                autosave.ROOT / "dgcloud/preempt.py",
                "--checkpoint",
                "42",
            ],
        )
        self.assertTrue(check)
        self.assertTrue(0 < timeout <= 180)
        self.attempts.append(self.now)
        self.advance(20)

    def test_five_minute_intervals_and_final_minute(self):
        autosave.schedule("42", 4600, 3600)
        self.assertEqual(self.attempts, [*range(1000, 4600, 300), 4540])

    def test_failure_cannot_cancel_last_save(self):
        def fail_first(*args, **kwargs):
            self.save(*args, **kwargs)
            if len(self.attempts) == 1:
                raise subprocess.CalledProcessError(1, "vp save")

        self.command.side_effect = fail_first
        autosave.schedule("42", 4600, 3600)
        self.assertEqual(self.attempts, [*range(1000, 4600, 300), 4540])
        self.assertIn("Save failed ·", self.errors.getvalue())

    def test_short_lease_late_start_and_expiry(self):
        autosave.schedule("42", 1600, 600)
        self.assertEqual(self.attempts, [1000, 1300, 1540])
        self.now = 5000
        autosave.schedule("42", 5100, 3600)
        self.assertEqual(self.attempts, [1000, 1300, 1540, 5000, 5040])
        autosave.schedule("42", 4900, 3600)
        self.assertEqual(self.attempts, [1000, 1300, 1540, 5000, 5040])

    def test_current_boot_and_identity(self):
        vm = {
            "id": "42",
            "status": "RUNNING",
            "lastStartTimestamp": "1970-01-01T00:10:00Z",
            "scheduling": {"maxRunDuration": {"seconds": "3600"}},
            "resourceStatus": {
                "scheduling": {"terminationTimestamp": "1970-01-01T01:09:55Z"}
            },
        }
        with (
            patch.object(autosave.metadata, "read", return_value=("42", None)),
            patch.object(autosave, "Cloud"),
            patch.object(autosave.lifecycle, "inventory") as inventory,
        ):
            inventory.return_value = [dict(vm, id="99"), vm]
            self.assertEqual(autosave.current_lease(), ("42", 4195, 3600))
            del vm["resourceStatus"]
            vm["lastStartTimestamp"] = "1970-01-01T02:00:00Z"
            vm["scheduling"]["maxRunDuration"]["seconds"] = "900"
            self.assertEqual(autosave.current_lease(), ("42", 8100, 900))
            vm["status"] = "TERMINATED"
            with self.assertRaisesRegex(RuntimeError, "running worker"):
                autosave.current_lease()
