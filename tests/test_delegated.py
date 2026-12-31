"""The trusted publisher rechecks every pinned copy before reporting success."""

import contextlib
import hashlib
import io
import json
import os
import runpy
import sys
import tempfile
import unittest
from types import SimpleNamespace
from unittest.mock import Mock, call, patch

from vp import regional


class Delegated(unittest.TestCase):
    def setUp(self):
        self.stage = {
            "submitted": True,
            "cpu": "publisher",
            "cpu_zone": "us-central1-a",
            "operation": "a" * 32,
            "repository": "owner/data",
        }
        self.record = {"handoff": self.stage}
        self.copies = [
            SimpleNamespace(
                published=SimpleNamespace(commit=ch * 40),
                expected=SimpleNamespace(revision=ch * 64),
            )
            for ch in "bc"
        ]
        self.client = Mock()
        self.enterContext(contextlib.redirect_stdout(io.StringIO()))

    def verify(self):
        source = (
            regional.SCRIPT.read_text().split("<<'VERIFY'\n")[1].split("\nVERIFY\n")[0]
        )
        target = SimpleNamespace(
            repository=SimpleNamespace(
                repository=self.stage["repository"], repo_type="dataset"
            )
        )
        operation = SimpleNamespace(
            status="succeeded",
            published=True,
            cleaned=True,
            targets=[target],
            jobs=["b", "c"],
        )
        offload = Mock()
        offload.load_operation.return_value = operation
        offload.completed_copies.return_value = self.copies
        cloud = Mock()
        cloud.for_target.return_value = self.client
        modules = {
            "viper": SimpleNamespace(_offload=offload),
            "viper.cloud": SimpleNamespace(ViperCloud=cloud),
        }
        out = io.StringIO()
        with (
            patch.dict(sys.modules, modules),
            patch.dict(os.environ, VIPER_HF_REPOSITORY=self.stage["repository"]),
            patch.object(sys, "argv", ["-", "/workspace", self.stage["operation"]]),
            contextlib.redirect_stdout(out),
            tempfile.NamedTemporaryFile(mode="w", suffix=".py") as script,
        ):
            script.write(source)
            script.flush()
            runpy.run_path(script.name)
        return out.getvalue().strip()

    def test_record_proof_before_releasing_publisher(self):
        line = self.verify()
        self.assertEqual(
            self.client.verify_copy.call_args_list, [call(c) for c in self.copies]
        )
        digest = hashlib.sha256(
            "".join(f"{ch * 40} {ch * 64}\n" for ch in "bc").encode()
        )
        self.assertEqual(json.loads(line)["proof"], digest.hexdigest())
        cloud = Mock()
        cloud.call.side_effect = [{"variableValue": "0\n" + line}, {}]
        cloud.wait.return_value = {}
        saved = []
        with patch(
            "vp.leases.save", side_effect=lambda r: saved.append(dict(r["handoff"]))
        ):
            regional._stopped(cloud, self.record, {})
        self.assertEqual(saved[0]["receipt"], json.loads(line))
        self.assertEqual(saved[0]["terminal_exit"], 0)
        self.assertEqual(self.stage["cpu_exit"], 0)

    def test_corrupt_second_copy_fails_readback(self):
        self.client.verify_copy.side_effect = [None, ValueError("wrong bytes")]
        with self.assertRaisesRegex(ValueError, "wrong bytes"):
            self.verify()

    def test_wrong_operation_target_or_proof_rejected(self):
        receipt = json.loads(self.verify())
        for change in [
            {"operation": "d" * 32},
            {"repository": "other/data"},
            {"copies": True},
            {"commit": "main"},
            {"manifest": ""},
            {"proof": "x" * 64},
        ]:
            line = json.dumps(receipt | change, sort_keys=True)
            self.assertIsNone(regional._publication_receipt(self.stage, ["0", line]))

    def test_bare_zero_retries_without_deletion(self):
        cloud = Mock()
        cloud.call.return_value = {"variableValue": "0"}
        with patch.object(regional, "_retry_wait", return_value=30):
            self.assertEqual(regional._stopped(cloud, self.record, {}), 30)
        cloud.call.assert_called_once()
        self.assertNotIn("receipt", self.stage)
        self.assertNotIn("terminal_exit", self.stage)
