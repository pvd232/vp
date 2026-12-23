"""Target discovery and exact worker save routing."""

import io
import json
import unittest
from contextlib import redirect_stdout
from unittest.mock import Mock, patch

from vp import lifecycle


class TargetTest(unittest.TestCase):
    def setUp(self):
        self.vm = {
            "name": "vp-gpu-123-456",
            "status": "RUNNING",
            "zone": "asia-east1-a",
            "id": "12",
        }
        self.inventory = self.enterContext(patch.object(lifecycle, "inventory"))
        self.inventory.return_value = [self.vm]

    def test_exact_names_without_local_lease(self):
        with redirect_stdout(io.StringIO()) as out:
            self.assertEqual(lifecycle.list_targets(None), 0)
        self.assertEqual(
            out.getvalue().splitlines()[1].split(),
            ["vp-gpu-123-456", "gpu", "asia-east1-a", "RUNNING"],
        )

    def test_json_preserves_multiple_targets(self):
        self.inventory.return_value.append(
            dict(self.vm, name="vp-gpu-123-123", status="TERMINATED")
        )
        with redirect_stdout(io.StringIO()) as out:
            self.assertEqual(lifecycle.list_targets(None, as_json=True), 0)
        self.assertEqual(
            json.loads(out.getvalue()),
            [
                {
                    "name": "vp-gpu-123-123",
                    "role": "gpu",
                    "zone": "asia-east1-a",
                    "state": "STOPPED",
                },
                {
                    "name": "vp-gpu-123-456",
                    "role": "gpu",
                    "zone": "asia-east1-a",
                    "state": "RUNNING",
                },
            ],
        )
        self.inventory.assert_called_once_with(None)

    def test_empty_json(self):
        self.inventory.return_value = []
        with redirect_stdout(io.StringIO()) as out:
            self.assertEqual(lifecycle.list_targets(None, as_json=True), 0)
        self.assertEqual(json.loads(out.getvalue()), [])

    def test_remote_save_action_precedes_instance_id(self):
        with (
            patch.object(lifecycle, "local_name", return_value=None),
            patch.object(lifecycle, "ssh_route", return_value=(["ssh"], [])),
            patch.object(lifecycle.subprocess, "run") as run,
        ):
            run.return_value = Mock(returncode=0, stdout="Periodic saves enabled")
            for mode in ("watch", "hush", "status"):
                lifecycle.save_one(None, self.vm, mode=mode)
                command = run.call_args.args[0][-1]
                self.assertTrue(command.endswith(f" save {mode} --instance-id 12"))
