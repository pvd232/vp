"""Exercise the coordinator with real Git repositories and a disposable remote."""

import base64
import hashlib
import subprocess
from unittest.mock import patch

from tests.test_worker import WorkerCase, git
from vp import git_sync, preempt, recovery, restore


class GitSyncTests(WorkerCase):
    def setUp(self):
        super().setUp()
        self.remote = self.root / "remote.git"
        git(self.root, "clone", "-q", "--bare", self.repo, self.remote)
        url = "git@github.com:example/demo.git"
        git(self.repo, "remote", "add", "origin", url)
        self.client = self._recovery_client(restore.repository_id(url, "demo", "main"))
        self.archive = self.root / "save.tar.gz"
        run = subprocess.run

        def dispatch(args, **kwargs):
            if args[0] == "git":
                args = [str(self.remote) if item == url else item for item in args]
                if "--get-url" in args:
                    return subprocess.CompletedProcess(
                        args, 0, stdout=(url + "\n").encode()
                    )
                kwargs.get("env", {})["GIT_ALLOW_PROTOCOL"] = "file"
                return run(args, **kwargs)
            self.assertEqual(args[:3], ["gcloud", "storage", "cp"])
            data = args[-2].read_bytes()
            self.archive.write_bytes(data)
            self.client.call.return_value = {
                "md5Hash": base64.b64encode(
                    hashlib.md5(data, usedforsecurity=False).digest()
                ).decode()
            }
            return subprocess.CompletedProcess(args, 0)

        self.enterContext(patch.object(subprocess, "run", side_effect=dispatch))
        self.enterContext(patch.object(git_sync.shutil, "which", return_value=None))
        self.enterContext(
            patch.object(
                preempt, "publications", return_value="0 retried · 2 published"
            )
        )

    def test_unpublished_message_checked_even_on_new_branch(self):
        git(self.repo, "commit", "--allow-empty", "-qm", "password=fixture")
        git(self.repo, "commit", "--allow-empty", "-qm", "later work")
        head = git(self.repo, "rev-parse", "HEAD")
        # A stale local remote-tracking tip cannot exempt the first commit.
        git(self.repo, "update-ref", "refs/remotes/origin/topic", head)
        with (
            patch.object(
                git_sync,
                "_transport",
                return_value=f"{self.revision}\trefs/heads/main\n".encode(),
            ) as transport,
            self.assertRaisesRegex(ValueError, "credential in Git commit"),
        ):
            git_sync.publish(self.repo, "example/demo", "topic", head)
        transport.assert_called_once_with(
            self.repo, "example/demo", "ls-remote", "--refs", "refs/*"
        )

    def test_manual_save_and_restore(self):
        (self.repo / "file").write_text("staged")
        git(self.repo, "add", "file")
        (self.repo / "file").write_text("working")
        (self.repo / "new.py").write_text("x=1")
        pointer = self.repo / ".viper/pointers/versions" / ("b" * 64 + ".sha256")
        pointer.parent.mkdir(parents=True)
        pointer.write_text("a" * 64)
        self.assertIn("would sync", preempt.save_here(dry_run=True))
        self.assertEqual(git(self.repo, "rev-parse", "HEAD"), self.revision)
        receipt = preempt.save_here()
        head = git(self.remote, "rev-parse", "main")
        self.assertIn(f"GitHub main {head[:7]} pushed", receipt)
        self.assertEqual(git(self.repo, "status", "--porcelain"), "")
        self.assertEqual(git(self.remote, "show", "main:file"), "working")
        self.assertEqual(git(self.remote, "show", "main:new.py"), "x=1")
        self.assertEqual(
            git(self.remote, "show", "main:" + str(pointer.relative_to(self.repo))),
            "a" * 64,
        )
        checkout = self.root / "fresh"
        git(self.root, "clone", "-q", self.remote, checkout)
        recovery.apply(checkout, self.archive, head)
        self.assertEqual(git(checkout, "status", "--porcelain"), "")
        preempt.save_here()
        self.assertEqual(head, git(self.remote, "rev-parse", "main"))

    def test_retry_and_unchanged(self):
        (self.repo / "new.py").write_text("x=2")
        with patch.object(git_sync, "publish", side_effect=RuntimeError("offline")):
            self.assertIn("offline", preempt.save_here(automatic=True))
        self.assertTrue(self.archive.exists())
        self.assertFalse((self.root / "last-checkpoint").exists())
        head = git(self.repo, "rev-parse", "HEAD")
        saved = self.archive.stat().st_mtime_ns
        self.assertIn("pushed", preempt.save_here(automatic=True))
        self.assertEqual(git(self.remote, "rev-parse", "main"), head)
        self.assertEqual(self.archive.stat().st_mtime_ns, saved)
        self.assertFalse((self.root / "pending-github").exists())
        with patch.object(git_sync, "publish", side_effect=AssertionError):
            self.assertIn("unchanged", preempt.save_here(automatic=True))

    def test_divergence_keeps_recovery(self):
        git(self.repo, "commit", "--allow-empty", "-qm", "other")
        other = git(self.repo, "rev-parse", "HEAD")
        git(self.repo, "push", "-q", self.remote, "main")
        git(self.repo, "reset", "--hard", self.revision)
        (self.repo / "file").write_text("latest")
        with self.assertRaisesRegex(RuntimeError, "GitHub sync failed"):
            preempt.save_here()
        self.assertTrue(self.archive.exists())
        self.assertEqual(git(self.remote, "rev-parse", "main"), other)

    def test_reject_wrong_tip_and_sensitive_changes(self):
        with (
            patch.object(git_sync, "_transport", return_value=b"wrong"),
            self.assertRaisesRegex(RuntimeError, "changed during save"),
        ):
            git_sync.publish(self.repo, "example/demo", "main", self.revision)
        (self.repo / "file").write_text("password=do-not-publish\n")
        with self.assertRaisesRegex(RuntimeError, "credential"):
            preempt.save_here()
        self.assertEqual(git(self.remote, "rev-parse", "main"), self.revision)
        self.assertTrue(self.archive.exists())

    def test_saved_unmerged_branch_does_not_block_current_save(self):
        git(self.repo, "switch", "-qc", "data-stack-v2")
        (self.repo / "file").write_text("independent work")
        git(self.repo, "commit", "-qam", "independent branch")
        side = git(self.repo, "rev-parse", "HEAD")
        git(self.repo, "push", "-q", self.remote, "data-stack-v2")
        git(self.repo, "switch", "-q", "main")
        self.assertTrue(recovery.has_other_work(self.repo))
        (self.repo / "file").write_text("current branch")
        self.assertIn("GitHub main", preempt.save_here())
        self.assertEqual(git(self.remote, "rev-parse", "data-stack-v2"), side)
        self.assertEqual(git(self.repo, "rev-parse", "data-stack-v2"), side)
        self.assertEqual(git(self.remote, "show", "main:file"), "current branch")

        # A stale remote-tracking ref cannot prove current cloud residency.
        git(self.repo, "update-ref", "refs/remotes/origin/data-stack-v2", side)
        git(self.remote, "update-ref", "-d", "refs/heads/data-stack-v2")
        with self.assertRaisesRegex(ValueError, "data-stack-v2"):
            preempt.save_here()

    def test_local_ahead_branch_cannot_be_mistaken_for_saved_work(self):
        git(self.repo, "switch", "-qc", "topic")
        git(self.repo, "commit", "--allow-empty", "-qm", "published")
        git(self.repo, "push", "-q", self.remote, "topic")
        git(self.repo, "commit", "--allow-empty", "-qm", "local only")
        git(self.repo, "switch", "-q", "main")
        with self.assertRaisesRegex(ValueError, "refs/heads/topic"):
            preempt.save_here()
        self.assertFalse(self.archive.exists())

    def test_push_verified_before_release_and_branch_switch(self):
        git(self.repo, "switch", "-qc", "work/new")
        (self.repo / "new.py").write_text("x=3")
        self.assertIn("GitHub work/new", preempt.save_here())
        self.assertEqual(git(self.remote, "rev-parse", "main"), self.revision)
        self.assertEqual(git(self.remote, "show", "work/new:new.py"), "x=3")
