"""Check pinned cost declarations without accessing a cloud account."""

import json
import subprocess
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace

from vp import workload


class TestWorkload(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.repo = self.root / "source"
        self.git("init", "-q", str(self.repo))
        self.source = SimpleNamespace(bundle=self.root / "source.bundle", manifests={})

    def git(self, *args):
        return subprocess.check_output(
            [
                "git",
                "-C",
                self.repo if self.repo.exists() else self.root,
                "-c",
                "user.name=test",
                "-c",
                "user.email=test@example.com",
                *args,
            ],
            text=True,
        ).strip()

    def inventory(self, sizes):
        path = self.repo / "files.json"
        data = {
            str(i): {"file": {"remote_path": "gs://demo/x", "bytes": size}}
            for i, size in enumerate(sizes)
        }
        path.write_text(json.dumps(data))
        self.git("add", "files.json")
        self.git("commit", "-qm", "inventory")
        self.source.revision = self.git("rev-parse", "HEAD")
        path.unlink()
        self.source.manifests["pyproject.toml"] = b"""[tool.vp.cost]
location="US"
bucket="demo"
input_manifest="files.json"
input_paths=["*.file"]
"""

    def test_uses_frozen_bytes_once(self):
        self.inventory([120, 120])
        work = workload.resolve(self.source, {"disk_gib": 30})
        self.assertEqual((work.input_bytes, work.workspace_disk_gib), (120, 30))
        self.assertTrue(work.handoff)
        self.assertIsNone(work.output_bytes)

    def test_conflict(self):
        self.inventory([10, 20])
        with self.assertRaises(ValueError):
            workload.resolve(self.source, None)

    def test_invalid_selectors(self):
        self.inventory([5])
        declaration = self.source.manifests["pyproject.toml"]
        for key, value in [
            (b"demo", b"other"),
            (b"*.file", b"*.absent"),
            (b"files.json", b"../files.json"),
        ]:
            self.source.manifests["pyproject.toml"] = declaration.replace(key, value)
            with self.assertRaises(ValueError):
                workload.resolve(self.source, None)

    def test_literal(self):
        self.assertIsNone(workload.resolve(self.source, None))
        self.source.manifests["pyproject.toml"] = b"""[tool.vp.cost]
location="US"
input_bytes=200
output_bytes=15
"""
        self.assertEqual(workload.resolve(self.source, None).output_bytes, 15)

    def test_input_identity_tracks_frozen_inventory_not_prices_or_workspace(self):
        self.inventory([5])
        first = workload.input_identity(self.source)
        (self.repo / "files.json").write_text("{}")
        self.source.manifests["pyproject.toml"] += b"storage_hours=6\n"
        self.assertEqual(first, workload.input_identity(self.source))
        self.inventory([6])
        self.assertNotEqual(first, workload.input_identity(self.source))

    def test_input_identity_binds_pins_to_viper_destination(self):
        self.source.manifests["pyproject.toml"] = (
            b'[tool.vp.inputs]\na="' + b"f" * 64 + b'"'
        )
        self.source.bucket = None
        self.source.viper_manifest = None
        with self.assertRaisesRegex(ValueError, "VIPER cloud destination"):
            workload.input_identity(self.source)
        self.source.viper_manifest = (
            b'[storage]\ndestination="viper://owner/models"\n'
            b'[viper_cloud]\nprovider="gcs"\nbucket="demo-bucket"'
        )
        first = workload.input_identity(self.source)
        self.source.bucket = "alternate-bucket"
        self.assertNotEqual(first, workload.input_identity(self.source))
        self.source.bucket = None
        self.source.viper_manifest += b'\nprefix="other"'
        self.assertNotEqual(first, workload.input_identity(self.source))
        self.source.manifests["pyproject.toml"] = b'[tool.vp.inputs]\na="bad"'
        with self.assertRaisesRegex(ValueError, "Invalid pinned"):
            workload.input_identity(self.source)
