"""Prove independent cache invalidation and native CUDA attachment selection."""

import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

from vp import cli, project, seed, worker
from vp.capacity_advisor import Request


class CacheLayers(unittest.TestCase):
    def test_gpu_selects_cache_separately_from_cuda_boot(self):
        src = worker.Source(
            "demo",
            "main",
            "a" * 40,
            "",
            Path("/tmp/source.bundle"),
            {
                "pyproject.toml": b'[project]\nname="demo"',
                "uv.lock": b"lock",
                ".python-version": b"3.14",
                seed.MARKER: b"{}",
            },
        )
        url = "projects/lab-project/global/images/vp-demo-cpu-0123456789abcdef"
        choice = {
            "link": url,
            "cache_capable": True,
            "image_id": "231",
            "image_disk_gib": 50,
            "match": "compatible",
            "reason": "Cache hit",
            "image": "seed",
        }
        with patch.object(project, "selection", return_value=choice):
            boot, revision, details = worker.select_image(
                Mock(project="lab-project"), "gpu", "auto", src
            )
        self.assertIsNone(boot)
        self.assertEqual(revision, src.revision)
        self.assertEqual(details["cache_image"], url)
        self.assertEqual(details["boot_image"], worker.IMAGES["gpu"])
        request = cli.environment_cache_request(
            Request("gpu", "STANDARD", 600), details
        )
        self.assertEqual(request.total_disk_gib, 170)
        self.assertEqual(request.cache_image_id, "231")

    def test_legacy_donor_checks_targets_before_incremental_build(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp) / "demo"
            root.mkdir()
            donor = {"schema": 1, "project": "demo", "viper_revision": "a" * 40}
            actual = {**donor, "viper_revision": "b" * 40}
            components = {
                "viper-lake": {"toolchain": "leanprover/lean4:v4.28.0"},
                "project-lake": {"toolchain": "leanprover/lean4:v4.28.0"},
            }
            targets = [
                (root.parent / "viper/lean", ["probe"], "viper-lake"),
                (root / "lean", ["Demo"], "project-lake"),
            ]
            with (
                patch.object(
                    seed,
                    "seed_exists",
                    side_effect=lambda path, kind="-d": path.name != seed.LAYERS,
                ),
                patch.object(seed, "seed_json", return_value=donor),
                patch.object(seed, "current_identity", return_value=actual),
                patch.object(seed, "layers", return_value={"lean": components}),
                patch.object(seed, "builds", return_value=targets),
                patch.object(seed, "move_seed"),
                patch.object(seed, "lake_build") as build,
            ):
                self.assertTrue(seed.claim(root, seed=Path(temp)))
                self.assertEqual(
                    [call.kwargs for call in build.call_args_list],
                    [{"verify": True}, {"verify": True}],
                )
                with self.assertRaisesRegex(ValueError, "differs"):
                    seed.claim(root, strict=True, seed=Path(temp))

    def test_changed_lean_tree_rebuilds_only_its_component(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp) / "demo"
            root.mkdir()
            marker = {"schema": 1, "project": "demo", "viper_revision": "a" * 40}
            pin = "leanprover/lean4:v4.28.0"
            prior = {
                "schema": 1,
                "project": "demo",
                "lean": {
                    "viper-lake": {"toolchain": pin, "tree": "old"},
                    "project-lake": {"toolchain": pin, "tree": "same"},
                },
            }
            current = {
                **prior,
                "lean": {
                    **prior["lean"],
                    "viper-lake": {"toolchain": pin, "tree": "new"},
                },
            }
            targets = [
                (root.parent / "viper/lean", ["probe"], "viper-lake"),
                (root / "lean", ["Demo"], "project-lake"),
            ]
            with (
                patch.object(seed, "seed_exists", return_value=True),
                patch.object(seed, "seed_json", side_effect=[marker, prior]),
                patch.object(seed, "current_identity", return_value=marker),
                patch.object(seed, "layers", return_value=current),
                patch.object(seed, "builds", return_value=targets),
                patch.object(seed, "move_seed"),
                patch.object(seed, "lake_build") as build,
            ):
                self.assertTrue(seed.claim(root, seed=Path(temp)))
                self.assertEqual(
                    [call.kwargs for call in build.call_args_list],
                    [{}, {"verify": True}],
                )
