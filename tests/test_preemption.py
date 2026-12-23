"""Test manual, release and Spot recovery on actual Git checkouts."""

import base64
import hashlib
import io
import subprocess
from concurrent.futures import ThreadPoolExecutor
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from threading import Event
from types import SimpleNamespace
from unittest.mock import patch

from tests.test_worker import WorkerCase, git
from vp import preempt, recovery, restore


class Preemption(WorkerCase):
    def pointer(self):
        path = self.repo / ".viper/pointers/versions" / ("e" * 64 + ".sha256")
        path.parent.mkdir(parents=True)
        path.write_text("f" * 64)
        return path

    def upload_to(self, archive, client):
        run = subprocess.run

        def upload(args, **kwargs):
            if args[0] == "git":
                return run(args, **kwargs)
            if args[0] == "wall":
                self.assertIn("Save ID:", args[1])
                return subprocess.CompletedProcess(args, 0)
            self.assertEqual(args[:3], ["gcloud", "storage", "cp"])
            data = args[-2].read_bytes()
            archive.write_bytes(data)
            client.call.return_value = {
                "md5Hash": base64.b64encode(
                    hashlib.md5(data, usedforsecurity=False).digest()
                ).decode()
            }
            return subprocess.CompletedProcess(args, 0)

        return upload

    def autosave_fixture(self):
        client = self._recovery_client()
        self.marker = self.root / "last-checkpoint"
        self.archive = self.root / "saved.tar.gz"
        self.source = self.repo / "file"
        self.source.write_text("first")
        self.messages = []
        self.enterContext(
            patch.object(preempt, "notify", side_effect=self.messages.append)
        )
        self.commands = self.enterContext(
            patch.object(
                preempt.subprocess,
                "run",
                side_effect=self.upload_to(self.archive, client),
            )
        )
        self.publish = self.enterContext(
            patch.object(preempt, "publications", return_value="")
        )

    def managed(self):
        self.config.write_text(
            self.config.read_text()
            + '\n[storage]\ndestination="viper://owner/models"\n'
        )
        git(self.repo, "commit", "-qam", "cloud destination")
        self.revision = git(self.repo, "rev-parse", "HEAD")
        (self.root / "launch-revision").write_text(self.revision)
        python = self.repo / ".venv/bin/python"
        python.parent.mkdir(parents=True)
        python.touch()
        with (self.repo / ".git/info/exclude").open("a") as stream:
            stream.write("\n.venv/\n")
        return python

    def test_managed_save_without_publication_journal(self):
        python = self.managed()
        pinned = {
            "viper_cloud": {"provider": "gcs", "bucket": "original-bucket"},
            "storage": {"destination": "viper://owner/models"},
        }
        with (
            patch.object(preempt, "_manifest", return_value=pinned),
            patch.object(preempt.subprocess, "run") as run,
        ):
            run.return_value = subprocess.CompletedProcess([], 0, "saved", "")
            self.assertEqual(
                preempt.publications(self.repo, revision=self.revision), "saved"
            )
            self.assertEqual(
                run.call_args.args[0],
                [
                    python,
                    "-IBu",
                    preempt.__file__,
                    "--viper-save",
                    "original-bucket",
                    "viper",
                    "viper://owner/models",
                ],
            )
            self.config.write_text(
                self.config.read_text().replace("owner/models", "owner/other")
            )
            run.reset_mock()
            with self.assertRaisesRegex(RuntimeError, "recorded launch target"):
                preempt.publications(self.repo, revision=self.revision)
            run.assert_not_called()

    def test_manual_save_captures_new_publication_pointers(self):
        self.managed()
        self.autosave_fixture()
        pointer = None

        def publish(*args, **kwargs):
            nonlocal pointer
            if kwargs.get("require_complete"):
                self.assertTrue(kwargs["dry_run"])
                return ""
            pointer = self.pointer()
            return "saved"

        self.publish.side_effect = publish
        self.assertIn("saved", preempt.save_here())
        self.assertEqual(self.publish.call_count, 2)
        self.assertTrue(self.archive.is_file())
        assert pointer is not None
        pointer.unlink()
        git(self.repo, "restore", "file")
        recovery.apply(self.repo, self.archive, self.revision)
        self.assertEqual(pointer.read_text(), "f" * 64)

    def test_manual_source_archive_survives_invalid_viper_settings(self):
        self.managed()
        self.autosave_fixture()
        self.publish.side_effect = TypeError("invalid storage table")
        with self.assertRaisesRegex(RuntimeError, "invalid storage table"):
            preempt.save_here()
        self.assertTrue(self.archive.is_file())
        git(self.repo, "restore", "file")
        recovery.apply(self.repo, self.archive, self.revision)
        self.assertEqual(self.source.read_text(), "first")

    def test_modern_save_verifies_unqueued_objects(self):
        result = SimpleNamespace(
            status="plan",
            resident=2,
            queued=1,
            unsaved=1,
            pending_operations=0,
            ontology_records=1,
            ontology_bindings=0,
        )

        def save(*, root, plan, timeout_seconds, expected_target):
            self.assertEqual(root, Path.cwd())
            self.assertTrue(plan)
            self.assertEqual(expected_target.repository.bucket, "original-bucket")
            self.assertEqual(expected_target.destination.workspace, "models")
            return result

        api = SimpleNamespace(save=save)
        cloud = SimpleNamespace(
            GcsRepository=SimpleNamespace,
            PublicationTarget=SimpleNamespace,
            ViperCloudDestination=SimpleNamespace,
        )
        with (
            patch.dict(
                "sys.modules", {"viper": SimpleNamespace(api=api), "viper.cloud": cloud}
            ),
            self.assertRaisesRegex(RuntimeError, "VIPER save incomplete"),
        ):
            preempt.save_viper(
                True,
                ("original-bucket", "viper", "viper://owner/models"),
                require_complete=True,
            )

    def test_delayed_publication(self):
        self.autosave_fixture()
        (self.root / "watch-saves").touch()
        # Observe the coordinator precisely when it starts waiting for VIPER.
        waiting, release = Event(), Event()

        def delay(*args, **kwargs):
            self.assertTrue(release.wait(15))
            return ""

        self.publish.side_effect = delay

        def stage(message):
            if message == "Checking VIPER publications":
                waiting.set()

        with (
            patch.object(preempt.progress, "stage", side_effect=stage),
            ThreadPoolExecutor() as pool,
        ):
            save = pool.submit(preempt.save_here, automatic=True)
            try:
                self.assertTrue(waiting.wait(5))
                self.assertTrue(self.archive.exists())
                self.assertFalse(self.marker.exists())
                self.assertEqual(self.messages, [])
            finally:
                release.set()
            save.result(timeout=5)
        self.assertIn(
            restore.recovery_id(self.marker.read_text().splitlines()[1]),
            self.messages[0],
        )

    def test_failed_publication(self):
        self.autosave_fixture()
        preempt.save_here(automatic=True)
        previous = self.marker.read_bytes()
        self.source.write_text("second")
        self.publish.side_effect = RuntimeError("pending")
        with redirect_stderr(io.StringIO()):
            result = preempt.save_here(automatic=True, emergency=True)
        self.assertIn("incomplete", result)
        self.assertEqual(self.marker.read_bytes(), previous)
        self.assertFalse(any("Autosave verified" in msg for msg in self.messages))
        self.assertIn("Save ID:", self.messages[-1])
        git(self.repo, "restore", "file")
        recovery.apply(self.repo, self.archive, self.revision)
        self.assertEqual(self.source.read_text(), "second")

    def test_five_skipped_files(self):
        self.autosave_fixture()
        for index in range(5):
            (self.repo / f"private{index}.py").write_bytes(b"\0binary")
        result = preempt.save_here(automatic=True)
        self.assertIn("5 untracked files skipped", result)
        self.assertTrue(result.startswith("partial"))
        self.assertFalse(self.marker.exists())

    def test_unchanged_archive_checks_publications(self):
        self.autosave_fixture()
        preempt.save_here(automatic=True)
        self.commands.reset_mock()
        self.publish.reset_mock()
        result = preempt.save_here(automatic=True)
        self.assertIn("unchanged", result)
        self.publish.assert_called_once()
        self.assertFalse(
            any(c.args[0][0] == "gcloud" for c in self.commands.call_args_list)
        )

    def test_emergency_during_periodic_publication(self):
        self.autosave_fixture()
        periodic, emergency = Event(), Event()
        started, waiting, reported = Event(), Event(), Event()

        def delay(*args, **kwargs):
            gate = emergency if started.is_set() else periodic
            started.set()
            self.assertTrue(gate.wait(20))
            return ""

        self.publish.side_effect = delay

        def stage(message):
            if message == "Checking VIPER publications":
                waiting.set()

        def report(message):
            self.messages.append(message)
            if "Save ID:" in message:
                reported.set()

        with (
            patch.object(preempt.progress, "stage", side_effect=stage),
            patch.object(preempt, "notify", side_effect=report),
            ThreadPoolExecutor() as pool,
        ):
            first = pool.submit(preempt.save_here, automatic=True)
            try:
                self.assertTrue(waiting.wait(5))
                self.assertTrue(started.wait(5))
                self.source.write_text("emergency")
                second = pool.submit(preempt.rescue, "demo")
                self.assertTrue(reported.wait(5))
                self.assertIn("pending", self.messages[0])
                self.assertFalse(self.marker.exists())
                emergency.set()
                second.result(timeout=5)
                latest = self.marker.read_bytes()
                ident = restore.recovery_id(latest.decode().splitlines()[1])
                self.assertIn(ident, self.messages[0])
                self.assertFalse(first.done())
            finally:
                emergency.set()
                periodic.set()
            first.result(timeout=5)
        self.assertEqual(self.marker.read_bytes(), latest)

    def test_spot_saves_tracked_work(self):
        """Keep a usable archive even when shutdown interrupts artifact publishing."""
        client = self._recovery_client()
        archive = self.root / "saved.tar.gz"
        checkout = self.root / "fresh"
        git(self.root, "clone", "-q", self.repo, checkout)
        (self.repo / "file").write_text("new commit\n")
        git(self.repo, "commit", "-qam", "Unpublished")
        (self.repo / "file").write_text("edited\n")
        (self.repo / "new").write_bytes(b"\0new")
        git(self.repo, "add", "new")
        (self.repo / "private").write_text("untracked secret")
        (self.repo / "research.py").write_text("result = 2")
        pointer = self.pointer()
        with (
            patch.object(
                preempt.subprocess, "run", side_effect=self.upload_to(archive, client)
            ),
            patch.object(preempt, "publications", side_effect=RuntimeError("pending")),
            redirect_stdout(io.StringIO()) as output,
            redirect_stderr(io.StringIO()) as errors,
        ):
            preempt.rescue("demo")
        self.assertIn("saved ·", output.getvalue(), errors.getvalue())
        self.assertIn("pending", errors.getvalue())
        recovery.apply(checkout, archive, self.revision)
        self.assertEqual(
            git(checkout, "rev-parse", "HEAD"), git(self.repo, "rev-parse", "HEAD")
        )
        self.assertEqual((checkout / "file").read_text(), "edited\n")
        self.assertEqual((checkout / "new").read_bytes(), b"\0new")
        self.assertEqual(git(checkout, "diff", "--cached", "--name-only"), "new")
        self.assertEqual(
            (checkout / pointer.relative_to(self.repo)).read_bytes(),
            pointer.read_bytes(),
        )
        self.assertFalse((checkout / "private").exists())
        self.assertEqual((checkout / "research.py").read_text(), "result = 2")

    def test_untracked_source_round_trip(self):
        client = self._recovery_client()
        checkout = self.root / "fresh"
        git(self.root, "clone", "-q", self.repo, checkout)
        (self.repo / "file").write_text("staged")
        git(self.repo, "add", "file")
        (self.repo / "file").write_text("working")
        (self.repo / "src").mkdir()
        code = self.repo / "src/new job.py"
        code.write_bytes(b"print(42)\n")
        code.chmod(0o755)
        self.pointer()
        before = recovery.state(self.repo)
        preview = preempt.save_here(dry_run=True)
        self.assertIn("1 untracked file", preview)
        self.assertNotIn("skipped", preview)
        (self.repo / ".env").write_text("do not transfer")
        (self.repo / "private.py").write_text("do not transfer")
        (self.repo / "config.yaml").write_text("password: example")
        (self.repo / ".git/info/exclude").write_text("ignored.py\n")
        (self.repo / "ignored.py").write_text("do not transfer")
        (self.repo / "outside.py").symlink_to(self.root / "launch-project")
        (self.repo / "raw.py").write_bytes(b"\0binary")
        archive = self.root / "verified.tar.gz"
        with patch.object(
            preempt.subprocess, "run", side_effect=self.upload_to(archive, client)
        ):
            message = preempt.save_here()
        self.assertTrue(message.startswith("partial · saved · "), message)
        self.assertIn("1 untracked file · 5 untracked files skipped", message)
        self.assertEqual(recovery.state(self.repo), before)
        recovery.apply(checkout, archive, self.revision)
        self.assertEqual(recovery.state(checkout), before)
        self.assertEqual(recovery.pointers(checkout), recovery.pointers(self.repo))
        self.assertEqual((checkout / "src/new job.py").read_bytes(), code.read_bytes())
        self.assertTrue((checkout / "src/new job.py").stat().st_mode & 0o100)
        self.assertEqual(
            recovery.untracked(checkout) - recovery.pointers(checkout).keys(),
            {"src/new job.py"},
        )

    def test_changed_untracked_source_reports_partial(self):
        path = self.repo / "draft.py"
        path.write_text("first")

        def upload(*args, **kwargs):
            self.assertEqual(kwargs["sources"][0]["draft.py"][0], b"first")
            path.write_text("second")
            return "saved · verified"

        with patch.object(preempt, "backup", side_effect=upload):
            self.assertIn("partial · saved · verified", preempt.save_here())

    def test_reject_edits_during_upload(self):
        """Edits to existing paths matter even if the set of paths stays constant."""
        (self.repo / "file").write_text("first")
        for path in (self.repo / "file", self.pointer()):

            def upload(*args, path=path, **kwargs):
                path.write_text("b" * 64)
                return "saved"

            with (
                self.subTest(path=path),
                patch.object(preempt, "backup", side_effect=upload),
                self.assertRaisesRegex(RuntimeError, "changed during save"),
            ):
                preempt.save_here()

    def test_reject_unfinished_publications(self):
        with (
            patch.object(preempt, "backup", return_value="saved"),
            patch.object(preempt, "publications", side_effect=RuntimeError("pending")),
            self.assertRaisesRegex(RuntimeError, "saved.*pending"),
        ):
            preempt.save_here()

    def test_reject_wrong_branch(self):
        self._recovery_client()
        git(self.repo, "switch", "-qc", "separate")
        with self.assertRaisesRegex(ValueError, "launch branch"):
            preempt.save_here(dry_run=True)

    def test_reject_side_branch_and_stash(self):
        """No clean working tree can hide unsaved work on another branch."""
        git(self.repo, "switch", "-qc", "side")
        (self.repo / "file").write_text("another branch")
        git(self.repo, "commit", "-qam", "other")
        git(self.repo, "switch", "-q", "main")
        with patch.object(preempt, "backup") as backup:
            with self.assertRaisesRegex(ValueError, "other branches"):
                preempt.save_here()
            git(self.repo, "merge", "-q", "--ff-only", "side")
            (self.repo / "file").write_text("another stash")
            git(self.repo, "stash", "push", "-q")
            with self.assertRaisesRegex(ValueError, "stashes"):
                preempt.save_here()
            backup.assert_not_called()

    def remove_destination(self):
        git(self.repo, "rm", "-q", "viper.toml")
        git(self.repo, "commit", "-qm", "No cloud destination")
        (self.root / "launch-revision").write_text(git(self.repo, "rev-parse", "HEAD"))

    def test_reject_hidden_edits_without_destination(self):
        self.remove_destination()
        for flag in ("skip-worktree", "assume-unchanged"):
            with self.subTest(flag=flag):
                git(self.repo, "update-index", "--" + flag, "file")
                (self.repo / "file").write_text("hidden edit")
                self.assertEqual(git(self.repo, "status", "--porcelain"), "")
                with self.assertRaisesRegex(ValueError, "index"):
                    preempt.save_here()
                git(self.repo, "update-index", "--no-" + flag, "file")
                git(self.repo, "restore", "file")

    def test_reject_stash_without_destination(self):
        self.remove_destination()
        (self.repo / "file").write_text("only in stash")
        git(self.repo, "stash", "push", "-q")
        with self.assertRaisesRegex(ValueError, "no VIPER"):
            preempt.save_here()
