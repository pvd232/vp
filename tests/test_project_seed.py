"""Exercise source-bound CPU image identity and private bootstrap boundaries."""

import io
import json
import subprocess
import tarfile
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

from vp import project, seed, worker


class ProjectSeed(unittest.TestCase):
    def test_seed_identity_ignores_experiments_but_tracks_lean_and_viper(self):
        manifest = (
            b'[project]\nname="demo"\n[tool.uv.sources]\n'
            b'viper-provenance={path="../viper",editable=true}\n'
            b'[tool.vp]\nviper-revision="' + b"a" * 40 + b'"\n'
            b'lean-targets=["Target"]\nviper-lean-targets=["probe"]\n'
        )
        files = {
            "pyproject.toml": manifest,
            "uv.lock": b"lock",
            ".python-version": b"3.14",
        }
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)

            def git(*args):
                return (
                    subprocess.check_output(
                        [
                            "git",
                            "-C",
                            root,
                            "-c",
                            "user.name=test",
                            "-c",
                            "user.email=test@example.invalid",
                            *args,
                        ]
                    )
                    .decode()
                    .strip()
                )

            git("init", "-q")
            for name, value in files.items():
                (root / name).write_bytes(value)
            (root / "lean").mkdir()
            (root / "lean/Target.lean").write_text("def x := 1\n")
            git("add", ".")
            git("commit", "-qm", "first")
            first = seed.identity(root, git("rev-parse", "HEAD"), "demo", files)
            (root / "experiment.txt").write_text("new result")
            git("add", ".")
            git("commit", "-qm", "experiment")
            self.assertEqual(
                first, seed.identity(root, git("rev-parse", "HEAD"), "demo", files)
            )
            (root / "lean/Target.lean").write_text("def x := 2\n")
            git("commit", "-qam", "new Lean source")
            updated = seed.identity(root, git("rev-parse", "HEAD"), "demo", files)
            self.assertNotEqual(first["lean_tree"], updated["lean_tree"])
            changed = {
                **files,
                "pyproject.toml": manifest.replace(b"a" * 40, b"b" * 40),
            }
            self.assertNotEqual(
                updated, seed.identity(root, git("rev-parse", "HEAD"), "demo", changed)
            )

    def test_enhanced_bootstrap_requires_private_sources_and_hashes_extension(self):
        marker = json.dumps({"viper_revision": "a" * 40}).encode()
        manifests = {
            "pyproject.toml": b'[project]\nname="demo"',
            "uv.lock": b"lock",
            ".python-version": b"3.14",
            seed.MARKER: marker,
        }
        cloud = Mock(call=Mock(return_value={"id": "42"}))
        _, _, files = project.image_spec(cloud, "demo", manifests, with_tunnel=True)
        with self.assertRaisesRegex(ValueError, "Missing private"):
            project.bootstrap(
                files, {"source.bundle": b"x", "build-source.json": b"{}"}
            )
        archives = {
            "source.bundle": b"x",
            "viper.bundle": b"y",
            "build-source.json": b"{}",
        }
        data, setup = project.bootstrap(files, archives)
        with tarfile.open(fileobj=io.BytesIO(data)) as tar:
            self.assertEqual(
                set(tar.getnames()),
                {*manifests, *archives, *project.project_recipe(), "image_recipe.py"},
            )
        self.assertIn("mv project_seed.sh check_image.sh", setup)
        with self.assertRaisesRegex(ValueError, "changed"):
            project.bootstrap({**files, "seed.py": b"tampered"}, archives)

    def test_verified_compatible_image_reuses_cache_without_rebuilding(self):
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
        selection = {
            "project": "demo",
            "revision": src.revision,
            "link": "images/old",
            "expected": "new",
            "image": "old",
            "match": "compatible",
        }
        with patch.object(project, "selection", return_value=selection):
            link, _, selected = worker.select_image(
                Mock(project="lab"), "cpu", "auto", src
            )
            self.assertEqual(link, "images/old")
            self.assertEqual(
                (selected["match"], selected["image"]), ("compatible", "old")
            )
        with patch.object(
            project,
            "selection",
            return_value={
                **selection,
                "match": "exact",
                "link": "images/new",
                "image": "new",
            },
        ):
            self.assertEqual(
                worker.select_image(Mock(project="lab"), "cpu", "auto", src)[2][
                    "match"
                ],
                "exact",
            )

    def test_tunnel_seed_is_exact_with_or_without_tunnel(self):
        manifests = {
            "pyproject.toml": b'[project]\nname="demo"',
            "uv.lock": b"lock",
            ".python-version": b"3.14",
            seed.MARKER: b"{}",
        }
        base = {"id": "42"}
        name, _, files = project.image_spec(
            Mock(call=Mock(return_value=base)), "demo", manifests, with_tunnel=True
        )
        image = {
            "name": name,
            "family": "vp-demo-cpu",
            "status": "READY",
            "selfLink": "images/" + name,
            "creationTimestamp": "2026-12-19",
            "labels": {
                "managed-by": "vp",
                "verified": "yes",
                "tunnel": "yes",
                "runtime": project.runtime_key(base, files),
            },
        }
        for tunnel in (False, True):
            cloud = Mock(call=Mock(side_effect=[base, {"items": [image]}]))
            result = project.selection(
                cloud, "demo", manifests, "a" * 40, with_tunnel=tunnel
            )
            self.assertEqual((result["match"], result["image"]), ("exact", name))

    def test_missing_exact_seed_is_a_failure(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "absent"
            self.assertFalse(seed.claim(Path(tmp), seed=path))
            with self.assertRaisesRegex(ValueError, "Missing exact"):
                seed.claim(Path(tmp), strict=True, seed=path)
