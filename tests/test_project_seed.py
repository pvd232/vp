"""Exercise source-bound CPU image identity and private bootstrap boundaries."""

import io
import json
import os
import subprocess
import tarfile
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

from vp import project, seed, worker


class GitViperSeed(unittest.TestCase):
    def setUp(self):
        self.url = "https://github.com/example/viper.git"
        self.pin = "a" * 40
        self.files = {
            "pyproject.toml": (
                '[project]\nname = "rico"\n'
                f'dependencies = ["viper-provenance[gcs,torch] @ git+{self.url}@{self.pin}"]\n'
            ).encode(),
            "uv.lock": (
                '[[package]]\nname = "viper-provenance"\n'
                f'source = {{ git = "{self.url}?rev={self.pin}#{self.pin}" }}\n'
            ).encode(),
            ".python-version": b"3.13",
        }

    def identity(self):
        return seed.identity(Path("rico"), "HEAD", "rico", self.files)

    def test_public_image_uses_exact_commit_after_branch_moves(self):
        with tempfile.TemporaryDirectory() as tmp:
            work = Path(tmp)
            repo = work / "source"
            subprocess.run(["git", "init", "-q", repo], check=True)
            for name, value in self.files.items():
                (repo / name).write_bytes(value)
            seed.git(repo, "add", ".")
            for subject in ("first", "second"):
                seed.git(
                    repo,
                    "-c",
                    "user.name=test",
                    "-c",
                    "user.email=test@example.org",
                    "commit",
                    "--allow-empty",
                    "-qm",
                    subject,
                )
            pin = seed.git(repo, "rev-parse", "HEAD^").decode().strip()
            launch = {"branch": "main", "revision": pin, "url": self.url}
            (work / "build-source.json").write_text(json.dumps(launch))
            with (
                patch.object(Path, "home", return_value=work),
                patch.dict(
                    os.environ,
                    {
                        "GIT_CONFIG_COUNT": "1",
                        "GIT_CONFIG_KEY_0": f"url.{repo.as_uri()}.insteadOf",
                        "GIT_CONFIG_VALUE_0": self.url,
                        "GIT_ALLOW_PROTOCOL": "file",
                    },
                ),
            ):
                checkout = seed.clone_inputs(work, self.identity())
            self.assertEqual(
                seed.git(checkout, "rev-parse", "HEAD").decode().strip(), pin
            )

    def test_verifier_rejects_compatible_cache_before_admission(self):
        selection = {"match": "compatible", "cache_image": "old"}
        with patch.object(
            worker, "select_image", return_value=(None, "", selection)
        ) as select:
            with self.assertRaisesRegex(ValueError, "verified"):
                project.verify_gpu_cache(Mock(), Mock(), "us-east1", Path("."))
            self.assertFalse(select.call_args.kwargs["with_tunnel"])
            with self.assertRaisesRegex(ValueError, "verified"):
                project.verify_gpu_cache(
                    Mock(), Mock(), "us-east1", Path("."), with_tunnel=True
                )
            self.assertTrue(select.call_args.kwargs["with_tunnel"])

    def test_git_pin_uses_python_only_and_invalidates_on_revision_change(self):
        marker = self.identity()
        self.assertIsNone(marker["viper_revision"])
        self.assertIsNone(marker["lean_tree"])
        self.assertEqual(seed.builds(Path("rico"), marker), [])
        for name in ("pyproject.toml", "uv.lock"):
            self.files[name] = self.files[name].replace(self.pin.encode(), b"b" * 40)
        updated = self.identity()
        self.assertIsNotNone(updated)
        self.assertNotEqual(marker, updated)

    def test_only_matching_full_git_pins_enable_cache(self):
        original = self.files.copy()
        for name, old, new in (
            ("pyproject.toml", self.pin, "main"),
            ("pyproject.toml", self.pin, "abcdef0"),
            ("pyproject.toml", "viper-provenance", "other"),
            ("uv.lock", "#" + self.pin, "#" + "b" * 40),
            ("uv.lock", self.url, self.url + "-other"),
        ):
            with self.subTest(name=name, old=old, new=new):
                self.files = original.copy()
                self.files[name] = original[name].replace(old.encode(), new.encode())
                self.assertIsNone(self.identity())

    def test_uv_source_pin(self):
        self.files["pyproject.toml"] = (
            '[project]\ndependencies = ["viper-provenance"]\n[tool.uv.sources]\n'
            f'viper-provenance = {{ git = "{self.url}", rev = "{self.pin}" }}\n'
        ).encode()
        self.assertIsNone(self.identity()["viper_revision"])

    def test_strict_python_claim_checks_layers_without_lean_or_sibling(self):
        marker = self.identity()
        with tempfile.TemporaryDirectory() as tmp:
            disk = Path(tmp)
            root = disk / "rico"
            root.mkdir()
            (disk / seed.MARKER).write_text(json.dumps(marker))

            def checkout(repo, command, ref):
                self.assertEqual(repo, root)
                if command == "rev-parse":
                    self.assertEqual(ref, "HEAD")
                    return b"HEAD"
                return self.files[ref.removeprefix("HEAD:")]

            with (
                patch.object(seed, "git", side_effect=checkout),
                patch.object(
                    seed, "seed_exists", side_effect=lambda p, kind: p.is_file()
                ),
                patch.object(
                    seed, "seed_json", side_effect=lambda p: json.loads(p.read_bytes())
                ),
                patch.object(seed, "run") as run,
            ):
                layers = seed.layers(root, marker)
                self.assertEqual(layers["lean"], {})
                path = disk / seed.LAYERS
                path.write_text(json.dumps(layers))
                self.assertTrue(seed.claim(root, strict=True, seed=disk))
                layers["python"]["lock"] = "wrong"
                path.write_text(json.dumps(layers))
                with self.assertRaisesRegex(ValueError, "layer identity"):
                    seed.claim(root, strict=True, seed=disk)
                run.assert_not_called()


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
