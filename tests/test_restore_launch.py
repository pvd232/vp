"""A worker restores user changes independently of the regional dependencies."""

from dataclasses import replace
from pathlib import Path

from tests.test_worker import WorkerCase, git
from vp import recovery, restore, worker


class RestoreLaunch(WorkerCase):
    def setUp(self):
        super().setUp()
        (self.repo / "uv.lock").write_text("locked")
        (self.repo / "lean").mkdir()
        (self.repo / "lean/Test.lean").write_text("def x := 1\n")
        git(self.repo, "add", ".")
        git(self.repo, "commit", "-qm", "environment")
        self.source = worker.prepare(self.repo, "main", self.root)

    def launch(self, *, corrupt=False):
        revision = self.source.revision
        archive, _ = recovery.snapshot(self.repo, revision, self.root)
        descriptor = {
            "bucket": "original-bucket",
            "object": restore.object_key(
                "a" * 32, "b" * 32, revision, "vp-cpu-1-1", archive
            ),
            "size": archive.stat().st_size,
            "generation": "42",
            "sha256": restore._digest(archive),
        }
        return self._install(
            replace(self.source, recovery=descriptor),
            recovery_data=b"bad" if corrupt else archive.read_bytes(),
        )

    def test_restore_user_work_after_verification(self):
        (self.repo / "file").write_text("worker commit\n")
        git(self.repo, "commit", "-qam", "unpublished")
        head = git(self.repo, "rev-parse", "HEAD")
        pointer = Path(".viper/pointers/versions") / ("f" * 64 + ".sha256")
        (self.repo / pointer).parent.mkdir(parents=True)
        (self.repo / pointer).write_text("e" * 64 + "\n")
        home, result = self.launch()
        self.assertEqual(result.returncode, 0, result.stderr)
        repo = home / "projects/demo"
        self.assertEqual(git(repo, "rev-parse", "HEAD"), head)
        self.assertEqual(git(repo, "branch", "--show-current"), "main")
        self.assertEqual((repo / "file").read_text(), "worker commit\n")
        self.assertEqual(
            (repo / pointer).read_bytes(), (self.repo / pointer).read_bytes()
        )
        markers = home / "tools/vp"
        self.assertEqual(
            (markers / "launch-revision").read_text().strip(), self.source.revision
        )
        self.assertEqual((markers / "launch-branch").read_text().strip(), "main")

    def test_reject_invalid_archive(self):
        home, result = self.launch(corrupt=True)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("integrity", result.stderr)
        self.assertFalse((home / "tools/vp/launch-revision").exists())

    def test_reject_changed_inputs_across_all_git_trees(self):
        (self.repo / "uv.lock").write_text("new lock")
        git(self.repo, "add", "uv.lock")
        (self.repo / "uv.lock").write_text("locked")
        home, result = self.launch()
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("changes runtime inputs", result.stderr)
        self.assertFalse((home / "tools/vp/launch-revision").exists())

    def test_reject_changed_viper_prefix_before_replay(self):
        original = self.config.read_text()
        self.config.write_text(original + '\nprefix = "other-workspace"\n')
        home, result = self.launch()
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("changes runtime inputs", result.stderr)
        self.assertEqual((home / "projects/demo/viper.toml").read_text(), original)
        self.assertFalse((home / "tools/vp/launch-revision").exists())

    def test_reject_changed_lean_sources(self):
        (self.repo / "lean/Test.lean").write_text("def x := 2\n")
        home, result = self.launch()
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("changes runtime inputs", result.stderr)
        self.assertFalse((home / "tools/vp/launch-revision").exists())
