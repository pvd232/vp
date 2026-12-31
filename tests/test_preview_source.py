"""Preview immutable Git data without cloning the selected branch."""

import subprocess
from unittest.mock import patch

from tests.test_worker import WorkerCase, git
from vp import worker, workload

URL = "git@github.com:team/demo.git"


class PreviewSource(WorkerCase):
    def setUp(self):
        super().setUp()

        # Run real Git against file-only test remotes. Production probes
        # intentionally disallow that protocol.
        def local_probe(repo, command, *args):
            self.assertEqual(command, "git")
            return git(repo, *args), ""

        self.enterContext(patch("vp.git_access._probe", local_probe))

    def test_remote_error_never_selects_a_local_branch(self):
        with (
            patch("vp.git_access._probe", return_value=(None, "offline")),
            self.assertRaisesRegex(ValueError, "offline"),
        ):
            worker.preview(URL, "main", self.root)

    def test_cold_preview_reads_large_manifests_but_skips_unrelated_data(self):
        git(self.repo, "config", "uploadpack.allowFilter", "true")
        git(self.root, "config", "--global", f"url.{self.repo.as_uri()}.insteadOf", URL)
        lock = b"#" * 90_000
        (self.repo / "uv.lock").write_bytes(lock)
        (self.repo / "data.bin").write_bytes(b"x" * 200_000)
        (self.repo / "pyproject.toml").write_text(
            '[tool.vp.cost]\nlocation="US"\nbucket="demo"\n'
            'input_manifest="inputs.json"\ninput_paths=["record"]\n'
        )
        (self.repo / "inputs.json").write_text(
            '{"record":{"remote_path":"gs://demo/a","bytes":123}}' + " " * 90_000
        )
        git(self.repo, "add", ".")
        git(self.repo, "commit", "-qm", "large data")
        data = git(self.repo, "rev-parse", "HEAD:data.bin")
        source = worker.preview(URL, "main", self.root)
        self.assertEqual(source.manifests["uv.lock"], lock)
        self.assertEqual(workload.resolve(source, None).input_bytes, 123)
        inventory = git(
            source.checkout, "rev-list", "--objects", "--missing=print", source.revision
        )
        self.assertIn("?" + data, inventory.splitlines())
        self.assertFalse((self.repo / ".git/shallow").exists())

    def test_forecast_skips_worktree_scan_and_lockfile(self):
        (self.repo / "uv.lock").write_text("version = 1")
        git(self.repo, "add", "uv.lock")
        git(self.repo, "commit", "-qm", "add lockfile")
        with patch("subprocess.check_output", wraps=subprocess.check_output) as run:
            source = worker.preview(self.repo, "main", self.root, forecast=True)
        self.assertNotIn("uv.lock", source.manifests)
        self.assertFalse(any("status" in call.args[0] for call in run.call_args_list))
        self.assertIn("uv.lock", worker.preview(self.repo, "main", self.root).manifests)

    def test_local_preview_ignores_edits_and_replacement_objects(self):
        self.config.write_text('bucket="ignored"')
        git(self.repo, "commit", "-qam", "new settings")
        git(self.repo, "branch", "saved", self.revision)
        git(self.repo, "replace", self.revision, "HEAD")
        self.config.write_text("uncommitted")
        with patch("vp.progress.run_git", side_effect=AssertionError):
            source = worker.preview(self.repo, "saved", self.root)
        self.assertEqual(source.revision, self.revision)
        self.assertEqual(source.bucket, "original-bucket")
        self.assertTrue(source.dirty)
        self.assertFalse((self.root / "source").exists())

    def test_remote_tip_controls_reuse_and_depth_one_fallback(self):
        git(self.repo, "remote", "add", "origin", "https://github.com/Team/demo")
        remote = self.root / "server"
        git(self.root, "clone", "-q", self.repo, remote)
        git(self.root, "config", "--global", f"url.{remote.as_uri()}.insteadOf", URL)
        with patch("vp.progress.run_git", side_effect=AssertionError):
            source = worker.preview(URL, None, self.root)
        self.assertEqual(source.checkout, self.repo)
        self.assertEqual((source.origin, source.branch, source.revision), (URL, "main", self.revision))
        self.assertEqual(source.bucket, "original-bucket")

        (remote / "viper.toml").write_text(
            self.config.read_text().replace("original", "new")
        )
        git(
            remote,
            "-c",
            "user.name=Test",
            "-c",
            "user.email=test@example.org",
            "commit",
            "-qam",
            "new settings",
        )
        revision = git(remote, "rev-parse", "HEAD")
        source = worker.preview(URL, "main", self.root)
        self.assertEqual((source.origin, source.branch, source.revision), (URL, "main", revision))
        self.assertEqual(source.bucket, "new-bucket")
        self.assertEqual(git(source.checkout, "rev-list", "--count", revision), "1")
        self.assertEqual(git(self.repo, "rev-parse", "HEAD"), self.revision)
        with self.assertRaises(subprocess.CalledProcessError):
            git(self.repo, "rev-parse", "--verify", "--quiet", revision + "^{commit}")

    def test_tag_cannot_substitute_for_branch(self):
        git(self.repo, "tag", "release")
        git(self.root, "config", "--global", f"url.{self.repo.as_uri()}.insteadOf", URL)
        for value in (self.repo, URL):
            with (
                self.subTest(value=value),
                self.assertRaisesRegex(ValueError, "branch"),
            ):
                worker.preview(value, "release", self.root)
