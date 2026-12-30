"""Run the private recipe and cache bootstrap without a cloud account."""

import io
import json
import os
import shutil
import subprocess
import sys
import tarfile
import tempfile
import unittest
from datetime import UTC, datetime
from pathlib import Path
from unittest.mock import Mock, patch

from vp import project, seed

SCRIPT = project.SCRIPTS / "project_seed.sh"
TOOLS = ("git", "rsync", "curl", "zstd", "uv")


class OfflineImage(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.manifests = {
            "pyproject.toml": b'[project]\nname="rico"',
            ".python-version": b"3.13",
            "uv.lock": b"",
            seed.MARKER: json.dumps({"viper_revision": None}).encode(),
        }

    def test_extend_only_target_install_and_reject_recipe_drift(self):
        path = self.root / "build_image.sh"
        original = (project.SCRIPTS / path.name).read_text()
        path.write_text(original)
        cmd = ["bash", SCRIPT, "prepare"]
        subprocess.run(cmd, cwd=self.root, check=True)
        self.assertEqual(
            path.read_text(), original.replace("python3 zstd\n", "python3 zstd rsync\n")
        )
        self.assertNotEqual(
            subprocess.run(cmd, cwd=self.root, check=False).returncode, 0
        )

    def test_fresh_verifier_uses_only_local_recipe_and_frozen_source(self):
        for tunnel in (False, True):
            _, _, files = project.image_spec(
                Mock(call=Mock(return_value={"id": "42"})),
                "rico",
                self.manifests,
                with_tunnel=tunnel,
            )
            archives = {"source.bundle": b"bundle", "build-source.json": b"{}"}
            data, setup = project.bootstrap(files, archives, offline=True)
            self.assertNotIn("image_recipe.py", setup)
            work = self.root / str(tunnel)
            with tarfile.open(fileobj=io.BytesIO(data)) as archive:
                archive.extractall(work, filter="data")
            subprocess.run(["bash", "-ec", setup], cwd=work, check=True)
            self.assertEqual(
                (work / "check_image.sh").read_bytes(), SCRIPT.read_bytes()
            )
            self.assertEqual(
                (work / "base_check_image.sh").read_bytes(), files["check_image.sh"]
            )
            archives["build-source.json"] = b'{"url":"https://example.org"}'
            with self.assertRaisesRegex(ValueError, "bundled"):
                project.bootstrap(files, archives, offline=True)

    def test_cache_tools_use_mounted_loader_helpers_and_arguments(self):
        def executable(name, script):
            path = self.root / name
            path.parent.mkdir(exist_ok=True, parents=True)
            path.write_text("#!/bin/sh\nset -eu\n" + script + "\n")
            path.chmod(0o755)

        executable(
            "usr/lib/x86_64-linux-gnu/ld-linux-x86-64.so.2",
            'test "$1" = --library-path; test "$2" = "${0%/*}"; shift 2; exec "$@"',
        )
        executable("usr/lib/git-core/git-remote-https", "exit 0")
        for tool in TOOLS:
            executable(
                ("usr/local/bin/" if tool == "uv" else "usr/bin/") + tool,
                'if [ "$1" = --exec-path ]; then echo "$GIT_EXEC_PATH"; '
                'else printf "%s\\n" "$0" "$@"; fi',
            )
        dest = self.root / "bin"
        cmd = ["bash", SCRIPT, "tools", self.root, dest]
        subprocess.run(cmd, check=True)
        for tool in TOOLS:
            output = subprocess.check_output([dest / tool, "one two", "*"], text=True)
            self.assertEqual(output.splitlines()[1:], ["one two", "*"])
        (self.root / "usr/bin/rsync").unlink()
        self.assertNotEqual(
            subprocess.run([*cmd[:-1], self.root / "second"], check=False).returncode, 0
        )

    @unittest.skipUnless(shutil.which("uv"), "requires uv")
    def test_cold_locked_sync_replaces_partial_verifier_environment(self):
        repo = self.root / "rico"
        repo.mkdir()
        manifest = repo / "pyproject.toml"
        manifest.write_text(
            '[project]\nname="rico"\nversion="1.0"\nrequires-python=">=3.11"\n'
        )
        (self.root / "base_check_image.sh").write_text(
            'set -eu\ntest "$UV_OFFLINE" = 1\nmkdir .venv\ntouch .venv/partial\n'
        )
        with patch.dict(
            os.environ,
            HOME=str(self.root),
            UV_CACHE_DIR=str(self.root / "cache"),
            UV_PYTHON=sys.executable,
            UV_OFFLINE="1",
            UV_NO_PROGRESS="1",
        ):
            subprocess.run(["uv", "lock", "--offline"], cwd=repo, check=True)
            seed.python_check(self.root, repo, "verify", seed.SEED)
            self.assertTrue((repo / ".venv/bin/python").is_file())
            self.assertFalse((repo / ".venv/partial").exists())
            manifest.write_text(manifest.read_text().replace("1.0", "2.0"))
            shutil.rmtree(repo / ".venv")
            with self.assertRaises(subprocess.CalledProcessError):
                seed.python_check(self.root, repo, "verify", seed.SEED)

    def test_strict_sync_never_retries_online(self):
        for match in ("exact", "compatible", "fallback"):
            with self.subTest(match=match):
                result = subprocess.run(
                    [
                        "bash",
                        project.SCRIPTS / "sync_environment.sh",
                        match,
                        "bash",
                        "-c",
                        'echo "$UV_OFFLINE $UV_PYTHON_DOWNLOADS"; exit 1',
                    ],
                    check=False,
                    cwd=self.root,
                    env=dict(os.environ, HOME=str(self.root), VP_REQUIRE_OFFLINE="1"),
                    capture_output=True,
                    text=True,
                )
                self.assertNotEqual(result.returncode, 0)
                self.assertEqual(
                    result.stderr.count("1 never"), int(match != "fallback")
                )
                self.assertNotIn("Synchronizing missing", result.stderr)

    def test_reuse_only_complete_recent_donors(self):
        image = {
            "name": "vp-rico-cpu-" + "0" * 16,
            "family": "vp-rico-cpu",
            "status": "READY",
            "selfLink": "old",
            "creationTimestamp": datetime.now(UTC).isoformat(),
            "labels": {
                "managed-by": "vp",
                "verified": "yes",
                "environment-cache": "yes",
            },
        }
        for complete in (False, True):
            if complete:
                image["labels"]["offline-tools"] = "v1"
            cloud = Mock(call=Mock(side_effect=[{"id": "42"}, {"items": [image]}]))
            choice = project.selection(cloud, "rico", self.manifests, "a" * 40)
            self.assertEqual(choice["match"], "compatible" if complete else "fallback")
