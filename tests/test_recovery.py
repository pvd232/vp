"""Recover a Git workspace between two ordinary checkouts without cloud access."""

import io
import json
import os
import subprocess
import tarfile
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from vp import recovery


def git(repo, *args):
    return subprocess.check_output(["git", "-C", repo, *args]).decode().strip()


class Recovery(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.enterContext(
            patch.dict(
                os.environ,
                {
                    "GIT_ALLOW_PROTOCOL": "file",
                    "GIT_CONFIG_GLOBAL": os.devnull,
                    "GIT_CONFIG_NOSYSTEM": "1",
                    "GIT_TERMINAL_PROMPT": "0",
                },
            )
        )
        self.source = self.root / "source"
        self.dest = self.root / "fresh"
        self.source.mkdir()
        git(self.source, "init", "-q", "-b", "work/model")
        git(self.source, "config", "user.email", "researcher@example.invalid")
        git(self.source, "config", "user.name", "Researcher")
        (self.source / "model").write_text("base\n")
        (self.source / ".gitignore").write_text("ignored\n")
        (self.source / ".python-version").write_text("3.12\n")
        (self.source / "uv.lock").write_bytes(b"lock")
        self.pointer = Path(".viper/pointers/versions") / ("f" * 64 + ".sha256")
        self.tracked = self.pointer.with_name("b" * 64 + ".sha256")
        (self.source / self.tracked).parent.mkdir(parents=True)
        (self.source / self.tracked).write_text("a" * 64)
        git(self.source, "add", ".")
        git(self.source, "commit", "-qm", "launch")
        self.base = git(self.source, "rev-parse", "HEAD")
        git(self.root, "clone", "-q", self.source, self.dest)

    def save(self):
        archive, _ = recovery.snapshot(self.source, self.base, self.root)
        return archive

    def test_snapshot_metadata_round_trip(self):
        for with_source in (False, True):
            with self.subTest(with_source=with_source):
                if with_source:
                    (self.source / "new.py").write_text("result = 1")
                archive, info = recovery.snapshot(self.source, self.base, self.root)
                with tarfile.open(archive) as payload:
                    self.assertEqual(
                        info, json.load(payload.extractfile("revision.json"))
                    )
                self.assertEqual(info.get("untracked", 0), int(with_source))
                self.assertFalse((self.root / "revision.json").exists())

    def edits(self):
        (self.source / "model").write_text("committed\n")
        git(self.source, "commit", "-qam", "unpublished")
        (self.source / "model").write_text("index\n")
        (self.source / "new data").write_bytes(bytes(range(256)))
        (self.source / self.tracked).write_text("e" * 64)
        git(self.source, "add", ".")
        (self.source / "model").write_text("work\n")
        (self.source / "uv.lock").write_bytes(b"changed")
        (self.source / self.pointer).write_text("a" * 64 + "\n")
        (self.source / "secrets").write_text("private")

    def test_save_freezes_captured_source_and_pointers(self):
        self.edits()
        edits = recovery.state(self.source)
        pointers = recovery.pointers(self.source)
        (self.source / "model").write_text("during save")
        (self.source / self.pointer).unlink()
        archive, _ = recovery.snapshot(
            self.source, self.base, self.root, captured=(edits, pointers)
        )
        recovery.apply(self.dest, archive, self.base)
        self.assertEqual(recovery.state(self.dest), edits)
        self.assertEqual(recovery.pointers(self.dest), pointers)

    def test_detects_unmerged_history_and_stashes(self):
        self.assertFalse(recovery.has_other_work(self.source))
        git(self.source, "switch", "-qc", "topic")
        (self.source / "model").write_text("unpublished")
        git(self.source, "commit", "-qam", "local")
        git(self.source, "switch", "-q", "work/model")
        self.assertTrue(recovery.has_other_work(self.source))
        git(self.source, "merge", "-q", "--ff-only", "topic")
        self.assertFalse(recovery.has_other_work(self.source))
        (self.source / "model").write_text("other work")
        git(self.source, "stash", "push", "-q")
        self.assertTrue(recovery.has_other_work(self.source))

    def test_reject_linked_worktree(self):
        other = self.root / "other"
        git(self.source, "worktree", "add", "-q", "--detach", other)
        (other / "model").write_text("edited separately")
        self.assertTrue(recovery.has_other_work(self.source))

    def test_reject_intent_to_add(self):
        (self.source / "new").write_text("partial")
        git(self.source, "add", "-N", "new")
        with self.assertRaisesRegex(ValueError, "git add"):
            self.save()

    def test_reject_file_directory_transitions(self):
        model = self.source / "model"
        model.unlink()
        model.mkdir()
        (model / "data").write_text("new")
        git(self.source, "add", "-A")
        with self.assertRaisesRegex(ValueError, "file-to-directory"):
            self.save()
        git(self.source, "commit", "-qm", "directory")
        self.base = git(self.source, "rev-parse", "HEAD")
        (model / "data").unlink()
        model.rmdir()
        model.write_text("restored")
        git(self.source, "add", "-A")
        with self.assertRaisesRegex(ValueError, "file-to-directory"):
            self.save()

    def test_replay_rejects_normalized_manifest_before_save(self):
        (self.source / ".gitattributes").write_text("uv.lock text eol=crlf\n")
        git(self.source, "add", ".gitattributes")
        (self.source / "uv.lock").write_bytes(b"updated\r\n")
        with self.assertRaisesRegex(ValueError, "manifests"):
            self.save()

    def test_reject_case_collisions_in_files_and_directories(self):
        # Materialize the source index directly, even on a case-insensitive host.
        git(self.source, "config", "core.ignorecase", "false")
        git(self.dest, "config", "core.ignorecase", "true")
        blob = git(self.source, "rev-parse", "HEAD:model")
        for paths in (("Cat", "cat"), ("Cat/a", "cat/b")):
            with self.subTest(paths=paths):
                git(self.source, "read-tree", "HEAD")
                for path in paths:
                    git(
                        self.source,
                        "update-index",
                        "--add",
                        "--cacheinfo",
                        "100644",
                        blob,
                        path,
                    )
                branch, head, staged, _ = recovery.state(self.source)
                captured = (branch, head, staged, b""), recovery.pointers(self.source)
                archive, _ = recovery.snapshot(
                    self.source, self.base, self.root, captured=captured
                )
                with self.assertRaisesRegex(ValueError, "case-sensitive"):
                    recovery.apply(self.dest, archive, self.base)
                self.assertFalse((self.dest / "Cat").exists())
                self.assertEqual(git(self.dest, "status", "--porcelain"), "")

    def test_round_trip(self):
        self.edits()
        origin = git(self.dest, "remote", "get-url", "origin")
        git(self.dest, "config", "user.name", "Recipient")
        before = recovery.state(self.source)
        archive = self.save()
        self.assertEqual(recovery.state(self.source), before)
        meta = recovery.apply(self.dest, archive, self.base)
        self.assertEqual(recovery.state(self.dest), before)
        self.assertEqual(git(self.dest, "config", "user.name"), "Recipient")
        self.assertEqual(git(self.dest, "remote", "get-url", "origin"), origin)
        self.assertEqual(recovery.pointers(self.dest), recovery.pointers(self.source))
        self.assertEqual(meta["base"], self.base)
        self.assertEqual(meta["head"], before[1])
        self.assertEqual(meta["branch"], "work/model")
        self.assertEqual(meta["changes"], 4)
        self.assertEqual(meta["pointers"], 2)
        self.assertFalse((self.dest / "secrets").exists())
        self.assertEqual((self.dest / "new data").read_bytes(), bytes(range(256)))

    def test_preview_checks_bare_or_working_copy_without_writing(self):
        self.edits()
        archive = self.save()
        bare = self.root / "bare"
        git(self.root, "clone", "--bare", "-q", self.dest, bare)
        for repo in (bare, self.dest):
            manifests = {}
            files = {p: p.read_bytes() for p in repo.rglob("*") if p.is_file()}
            recovery.apply(repo, archive, self.base, dry_run=True, manifests=manifests)
            self.assertEqual(
                manifests, {"uv.lock": b"changed", ".python-version": b"3.12\n"}
            )
            self.assertEqual(
                files, {p: p.read_bytes() for p in repo.rglob("*") if p.is_file()}
            )

    def test_untracked_sources_restore_without_staging(self):
        (self.source / "pyproject.toml").write_text('[project]\nname="new"\n')
        (self.source / "new.py").write_text("source")
        (self.source / "ignored").write_text("ignored")
        index = (self.source / ".git/index").read_bytes()
        archive = self.save()
        self.assertEqual((self.source / ".git/index").read_bytes(), index)
        manifests = {}
        meta = recovery.apply(self.dest, archive, self.base, manifests=manifests)
        self.assertEqual(meta["untracked"], 2)
        self.assertEqual(meta["skipped"], 0)
        self.assertEqual(
            manifests["pyproject.toml"], (self.source / "pyproject.toml").read_bytes()
        )
        self.assertEqual(recovery.untracked(self.dest), {"pyproject.toml", "new.py"})
        self.assertEqual(git(self.dest, "diff", "--cached"), "")

    def test_large_untracked_patch_cannot_block_tracked_save(self):
        (self.source / "model").write_text("edit")
        (self.source / "big.py").write_text("x\n" * 12000)
        with patch.object(recovery, "LIMIT", 32000):
            archive = self.save()
            meta = recovery.apply(self.dest, archive, self.base)
        self.assertEqual(meta["skipped"], 1)
        self.assertEqual((self.dest / "model").read_text(), "edit")
        self.assertFalse((self.dest / "big.py").exists())

    def test_unreadable_untracked_inventory_keeps_tracked_edits(self):
        (self.source / "model").write_text("edit")
        with patch.object(recovery, "untracked", side_effect=OSError):
            archive = self.save()
        meta = recovery.apply(self.dest, archive, self.base)
        self.assertIsNone(meta["skipped"])
        self.assertEqual((self.dest / "model").read_text(), "edit")

    def test_reject_conflicts(self):
        self.edits()
        archive = self.save()
        for name in ("model", "untracked", self.pointer):
            with self.subTest(name=name):
                file = self.dest / name
                file.write_bytes(b"do not overwrite")
                with self.assertRaisesRegex(ValueError, "stash"):
                    recovery.apply(self.dest, archive, self.base)
                self.assertEqual(file.read_bytes(), b"do not overwrite")
                self.assertEqual(git(self.dest, "rev-parse", "HEAD"), self.base)
                self.assertFalse((self.dest / "new data").exists())
                if name == "model":
                    git(self.dest, "restore", "model")
                else:
                    file.unlink()
        git(self.dest, "switch", "-qc", "other")
        with self.assertRaisesRegex(ValueError, "branch"):
            recovery.apply(self.dest, archive, self.base)
        git(self.dest, "switch", "-q", "work/model")
        with self.assertRaisesRegex(ValueError, "commit"):
            recovery.apply(self.dest, archive, "0" * 40)

    def test_reject_ignored_collision(self):
        (self.source / "ignored").write_text("added")
        git(self.source, "add", "-f", "ignored")
        (self.source / "model").unlink()
        (self.dest / "ignored").write_text("private")
        with self.assertRaises(ValueError):
            recovery.apply(self.dest, self.save(), self.base)
        self.assertEqual((self.dest / "ignored").read_text(), "private")
        self.assertEqual((self.dest / "model").read_text(), "base\n")

    def test_reject_hidden_edits(self):
        (self.source / "model").write_text("incoming")
        git(self.dest, "update-index", "--assume-unchanged", "model")
        (self.dest / "model").write_text("private")
        self.assertEqual(git(self.dest, "status", "--porcelain"), "")
        with self.assertRaisesRegex(ValueError, "index"):
            recovery.apply(self.dest, self.save(), self.base)
        with self.assertRaisesRegex(ValueError, "index"):
            recovery.snapshot(self.dest, self.base, self.root)
        self.assertEqual((self.dest / "model").read_text(), "private")

    def test_reject_ignored_symlink_parent(self):
        (self.source / "ignored").mkdir()
        (self.source / "ignored/data").write_text("new")
        git(self.source, "add", "-f", "ignored/data")
        outside = self.root / "elsewhere"
        outside.mkdir()
        (self.dest / "ignored").symlink_to(outside)
        with self.assertRaises(ValueError):
            recovery.apply(self.dest, self.save(), self.base)
        self.assertFalse((outside / "data").exists())
        self.assertTrue((self.dest / "ignored").is_symlink())

    def test_reject_symlink_manifest(self):
        (self.source / "uv.lock").unlink()
        (self.source / "uv.lock").symlink_to(self.root / "private")
        with self.assertRaisesRegex(ValueError, "regular file"):
            self.save()

    def test_reject_custom_filter_before_checkout(self):
        archive = self.save()
        sentinel = self.root / "unexpected"
        git(self.dest, "config", "filter.demo.smudge", f"touch {sentinel}")
        with self.assertRaisesRegex(ValueError, "filters"):
            recovery.apply(self.dest, archive, self.base)
        self.assertFalse(sentinel.exists())

    def test_conflicting_ref_rolls_back(self):
        self.edits()
        archive = self.save()
        ref_lock = self.dest / ".git/refs/heads/work/model.lock"
        ref_lock.parent.mkdir(exist_ok=True)
        ref_lock.touch()
        with self.assertRaisesRegex(ValueError, "update-ref"):
            recovery.apply(self.dest, archive, self.base)
        self.assertEqual(git(self.dest, "status", "--porcelain"), "")
        self.assertFalse((self.dest / self.pointer).exists())
        self.assertEqual(git(self.dest, "rev-parse", "HEAD"), self.base)

    def test_reject_bad_archive_members(self):
        baseline = self.save()
        with tarfile.open(baseline) as data:
            entries = [(entry, data.extractfile(entry).read()) for entry in data]
        bad = self.root / "bad.tar.gz"
        for member in (
            "../outside",
            "/tmp/outside",
            "tracked.patch",
            self.pointer.as_posix(),
        ):
            with self.subTest(member=member):
                with tarfile.open(bad, "w:gz") as out:
                    for info, body in entries:
                        out.addfile(info, io.BytesIO(body))
                    link = tarfile.TarInfo(member)
                    if member == self.pointer.as_posix():
                        link.type = tarfile.SYMTYPE
                        link.linkname = "../outside"
                    out.addfile(link)
                with self.assertRaises(ValueError):
                    recovery.apply(self.dest, bad, self.base)
                self.assertFalse((self.root / "outside").exists())
        with (
            patch.object(recovery, "LIMIT", 64),
            self.assertRaisesRegex(ValueError, "exceeds"),
        ):
            recovery.apply(self.dest, baseline, self.base)

    def test_reject_manifest_substitution(self):
        (self.source / "model").write_text("after\n")
        with (
            tarfile.open(self.save()) as original,
            tarfile.open(self.root / "bad", "w:gz") as out,
        ):
            for info in original:
                body = original.extractfile(info).read()
                if info.name == "revision.json":
                    meta = json.loads(body)
                    meta["manifests"]["uv.lock"] = "a" * 64
                    body = json.dumps(meta).encode()
                    info.size = len(body)
                out.addfile(info, io.BytesIO(body))
        with self.assertRaisesRegex(ValueError, "manifests"):
            recovery.apply(self.dest, self.root / "bad", self.base)
        self.assertEqual((self.dest / "model").read_text(), "base\n")
