"""Check the worker's receipt against committed inputs and installed metadata."""

import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from vp import environment, progress


class EnvironmentTests(unittest.TestCase):
    def test_direct_versions_exclude_uninstalled_extras_and_source_urls(self):
        project = {
            "dependencies": [
                "some_pkg[gcs] @ https://example.invalid/private.whl",
                "other>=0.1",
                "absent; platform_system == 'Windows'",
            ]
        }
        installed = [("Some-Pkg", "2.1"), ("Other", "1.5"), ("transitive", "3")]
        self.assertEqual(
            environment.libraries(project, installed), ["some_pkg 2.1", "other 1.5"]
        )
        self.assertEqual(environment.libraries(None, installed), [])

    def test_project_receipt_uses_the_launch_commit_and_actual_venv(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            repo = root / "repo"
            script = root / "vp/environment.py"
            script.parent.mkdir()
            script.write_bytes(Path(environment.__file__).read_bytes())

            def git(*args):
                return subprocess.check_output(
                    ["git", "-C", repo, *args], text=True
                ).strip()

            repo.mkdir()
            git("init", "-q")
            config = repo / "viper.toml"
            config.write_text('[viper_cloud]\nprovider="gcs"\nbucket="original-bucket"')
            (repo / "pyproject.toml").write_text('[project]\ndependencies=["demo>=1"]')
            git("add", ".")
            identity = ["-c", "user.name=test", "-c", "user.email=test@example.invalid"]
            git(*identity, "commit", "-qm", "launch")
            (root / "launch-revision").write_text(git("rev-parse", "HEAD"))
            config.write_text('[viper_cloud]\nprovider="gcs"\nbucket="other-bucket"')
            git(*identity, "commit", "-qam", "new revision")
            config.write_text("malformed")
            cmd = [sys.executable, "-IB", script]
            bucket = "VIPER bucket · gs://original-bucket"
            self.assertEqual(progress.run_setup(cmd, cwd=repo), [bucket])
            subprocess.run(
                [sys.executable, "-m", "venv", "--without-pip", ".venv"],
                cwd=repo,
                check=True,
            )
            site = next((repo / ".venv/lib").glob("python*/site-packages"))
            dist = site / "demo-1.2.dist-info"
            dist.mkdir()
            (dist / "METADATA").write_text(
                "Metadata-Version: 2.1\nName: demo\nVersion: 1.2\n"
            )
            lines = progress.run_setup([*cmd, "--python"], cwd=repo)
            self.assertEqual(lines[0], bucket)
            self.assertIn("Environment ready · 1 package · Python", lines[1])
            self.assertEqual(lines[2], "Libraries · demo 1.2")

            # A restore can change direct dependencies without changing the
            # launch commit that identifies the original recovery bucket.
            restored = site / "restored-2.0.dist-info"
            restored.mkdir()
            (restored / "METADATA").write_text(
                "Metadata-Version: 2.1\nName: restored\nVersion: 2.0\n"
            )
            (repo / "pyproject.toml").write_text(
                '[project]\ndependencies=["restored>=2"]'
            )
            lines = progress.run_setup([*cmd, "--python"], cwd=repo)
            self.assertEqual(lines[0], bucket)
            self.assertEqual(lines[2], "Libraries · restored 2.0")

    def test_unknown_or_invalid_destinations_are_omitted(self):
        from unittest.mock import patch

        for config in (
            {},
            "bad",
            {"provider": "s3", "bucket": "example"},
            {"provider": "gcs", "bucket": "bad\nname"},
        ):
            with patch.object(
                environment, "_manifest", return_value={"viper_cloud": config}
            ):
                self.assertIsNone(environment.viper_bucket(".", "HEAD"))

    def test_setup_and_recovery_share_destination_validation(self):
        remote = {"provider": "gcs", "bucket": "demo-bucket"}
        self.assertEqual(
            environment.viper_settings({"viper_cloud": remote}),
            ("demo-bucket", "viper", "local"),
        )
        self.assertEqual(
            environment.viper_settings({
                "viper_cloud": remote,
                "storage": {"destination": "viper://my-lab/my-model"},
            }),
            ("demo-bucket", "viper", "viper://my_lab/my_model"),
        )
        for prefix in ("../outside", "/outside", "some//path", "some/./path"):
            with self.subTest(prefix=prefix), self.assertRaises(ValueError):
                environment.viper_settings({"viper_cloud": dict(remote, prefix=prefix)})

    def test_workspace_disk_inventory_paginates_and_counts_unique_payloads(self):
        from unittest.mock import Mock
        from urllib.parse import parse_qs, urlparse

        gib = environment.GIB
        base = "viper/owner/workspace/"
        a, b, c = "a" * 64, "b" * 64, "c" * 64
        cloud = Mock()
        cloud.call.side_effect = [
            {
                "items": [{"name": base + "blobs/" + a, "size": str(10 * gib)}],
                "nextPageToken": "next",
            },
            {"items": [{"name": base + "blobs/" + b, "size": str(12 * gib)}]},
            {"items": [{"name": base + "inputs/" + c, "size": str(2 * gib)}]},
        ]
        self.assertEqual(
            environment.workspace_disk_gib(
                cloud,
                "demo-bucket",
                "viper",
                "viper://owner/workspace",
                50,
                hydrate=True,
                inputs={"input1": c, "input2": a},
            ),
            140,
        )
        self.assertEqual(
            parse_qs(urlparse(cloud.call.call_args_list[1].args[0]).query)["pageToken"],
            ["next"],
        )

    def test_snapshot_budget_counts_cache_once_and_reserves_parallel_staging(self):
        from types import SimpleNamespace as NS

        a, b = "a" * 64, "b" * 64
        copies = [
            NS(source_files=[NS(sha256=a, bytes=9), NS(sha256=b, bytes=3)]),
            NS(source_files=[NS(sha256=a, bytes=9)]),
        ]
        with tempfile.TemporaryDirectory() as tmp:
            objects = Path(tmp)
            self.assertEqual(environment.snapshot_disk_budget(copies, objects), 48)
            (objects / a[:2]).mkdir()
            (objects / a[:2] / a).write_bytes(b"x" * 9)
            self.assertEqual(environment.snapshot_disk_budget(copies, objects), 39)

    def test_preflight_rejects_insufficient_free_space_before_writing(self):
        from types import SimpleNamespace as NS
        from unittest.mock import patch

        gib = environment.GIB
        with (
            tempfile.TemporaryDirectory() as tmp,
            patch.object(
                environment.shutil, "disk_usage", return_value=NS(free=10 * gib)
            ),
        ):
            environment.require_disk_space(Path(tmp) / "not-yet-created", 5 * gib)
            with self.assertRaisesRegex(
                RuntimeError, "10.00 GiB free, 11.00 GiB required"
            ):
                environment.require_disk_space(Path(tmp), 6 * gib)


def test_recovery_syncs_catalog_once_after_success(tmp_path):
    import sys
    from unittest.mock import Mock, call, patch

    from vp import environment

    command = ["python", "recover"]
    with patch.object(environment.subprocess, "run", return_value=Mock(returncode=0)) as run:
        environment.fetch_artifacts(tmp_path, command)
    assert run.call_args_list == [
        call(command, cwd=tmp_path, stdout=sys.stderr, check=False),
        call(["python", "-IBu", "-m", "viper.cli", "catalog", "sync"], cwd=tmp_path, stdout=sys.stderr, check=False),
    ]
