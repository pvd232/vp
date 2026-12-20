"""Exercise the real worker installer with local bundles and no network."""

import os
import tarfile
from dataclasses import replace
from pathlib import Path
from unittest.mock import patch

from vp import worker
from tests.test_images import FILES, UPDATED, client, seed
from tests.test_worker import WorkerCase, git


class RestoreLaunch(WorkerCase):
    def _source(self):
        """Record what the locked installer sees before it can change the checkout."""
        for name, contents in FILES.items():
            (self.repo / name).write_bytes(contents)
        git(self.repo, "add", ".")
        git(self.repo, "commit", "-qm", "environment")
        uv = self.root / "uv"
        uv.write_text(
            "#!/bin/sh\n"
            'test "$*" = "sync --locked" || exit 1\n'
            'cp uv.lock "$HOME/installed.lock"\n'
            'echo "${UV_OFFLINE:-online}" >> "$HOME/attempts"\n'
        )
        uv.chmod(0o700)
        self.enterContext(
            patch.dict(
                os.environ, PATH=str(self.root) + os.pathsep + os.environ["PATH"]
            )
        )
        os.environ.pop("UV_OFFLINE", None)
        return worker.prepare(self.repo, "main", self.root)

    def test_restores_before_sync(self):
        """Rebuild the saved worktree and install its dependencies on a fresh worker."""
        from vp import recovery

        source = self._source()
        (self.repo / "file").write_text("worker commit\n")
        git(self.repo, "commit", "-qam", "unpublished")
        head = git(self.repo, "rev-parse", "HEAD")
        (self.repo / "uv.lock").write_bytes(UPDATED["uv.lock"])
        pointer = Path(".viper/pointers/versions") / ("f" * 64 + ".sha256")
        (self.repo / pointer).parent.mkdir(parents=True)
        (self.repo / pointer).write_text("e" * 64 + "\n")
        archive, _ = recovery.snapshot(self.repo, source.revision, self.root)
        home, result = self._install(
            replace(source, recovery=archive, manifests=UPDATED)
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        repo = home / "projects/demo"
        self.assertEqual(git(repo, "rev-parse", "HEAD"), head)
        self.assertEqual(git(repo, "branch", "--show-current"), "main")
        self.assertEqual((repo / "file").read_text(), "worker commit\n")
        self.assertEqual(
            (repo / pointer).read_bytes(), (self.repo / pointer).read_bytes()
        )
        self.assertEqual((home / "installed.lock").read_bytes(), UPDATED["uv.lock"])
        self.assertEqual((home / "attempts").read_text(), "online\n")
        markers = home / "tools/vp"
        self.assertEqual(
            (markers / "launch-revision").read_text().strip(), source.revision
        )
        self.assertEqual((markers / "launch-branch").read_text().strip(), "main")

    def test_rejects_invalid_archive_before_sync(self):
        """A failed restore cannot start dependency setup or a new recovery chain."""
        source = self._source()
        bad = self.root / "bad.tar.gz"
        bad.write_bytes(b"invalid archive")
        home, result = self._install(replace(source, recovery=bad))
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("Restore failed", result.stderr)
        self.assertFalse((home / "installed.lock").exists())
        self.assertFalse((home / "tools/vp/launch-revision").exists())

    def test_excludes_unselected_archive(self):
        source = self._source()
        leftover = self.root / "recovery.tar.gz"
        leftover.write_bytes(b"stale")
        for selected in (None, source):
            with tarfile.open(worker.package(self.root, selected)) as payload:
                self.assertNotIn("recovery.tar.gz", payload.getnames())
                self.assertEqual(
                    "source.bundle" in payload.getnames(), selected is not None
                )
        link = self.root / "linked"
        link.symlink_to(leftover)
        with self.assertRaisesRegex(ValueError, "regular recovery archive"):
            worker.package(self.root, replace(source, recovery=link))

    def test_refreshes_environment_on_restore(self):
        """Only the effective restored inputs qualify an image for offline sync."""
        source = replace(
            self._source(), recovery=self.root / "recovery.tar.gz", manifests=UPDATED
        )
        for manifests, expected in ((FILES, "compatible"), (UPDATED, "exact")):
            with self.subTest(expected=expected):
                _, _, details = worker.select_image(
                    client(seed(manifests)), "cpu", "auto", source
                )
                self.assertEqual(details["match"], expected)
