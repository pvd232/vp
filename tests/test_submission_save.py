"""Admission requires both a GCS recovery copy and a VIPER operation."""

import json
import os
from pathlib import Path
from unittest.mock import Mock, patch

from tests import test_preemption
from tests.test_worker import WorkerCase, git
from vp import lifecycle, preempt, publisher, recovery, regional


class SubmittedSave(WorkerCase):
    managed = test_preemption.Preemption.managed
    autosave_fixture = test_preemption.Preemption.autosave_fixture
    upload_to = test_preemption.Preemption.upload_to

    def setUp(self):
        super().setUp()
        self.managed()
        git(self.repo, "remote", "add", "origin", "https://github.com/example/demo.git")
        (self.root / "private-project").touch()
        self.stage = {
            "submitted": True,
            "bucket": "vp-stage-" + "c" * 32,
            "repository": "approved/data",
        }
        (self.root / "launch-stage").write_text(
            self.stage["bucket"] + "\napproved/data\n"
        )
        (self.root / "launch-submitted").write_text(self.stage["bucket"] + "\n")
        self.enterContext(
            patch.dict(
                os.environ,
                VP_HANDOFF="1",
                VP_SUBMITTED="1",
                VIPER_STAGING_BUCKET=self.stage["bucket"],
                VIPER_HF_REPOSITORY=self.stage["repository"],
            )
        )
        self.autosave_fixture()
        self.operation = "e" * 32
        self.publish.return_value = (
            "VIPER complete · 1 resident · 1 queued · 0 records · 0 bindings · handoff "
            + self.operation
        )

    def test_source_and_operation_are_persisted_before_release(self):
        result = preempt.save_project("demo", remote=True)
        self.assertTrue(self.archive.is_file())
        self.assertFalse((self.root / "pending-github").exists())
        self.assertIn("gs://original-bucket · GCS only · VIPER complete", result)
        vm = {"name": "vp-gpu-1-2", "id": "42", "status": "RUNNING"}
        record = {
            "zone": "zone",
            "network": {"private_google_access": True},
            "handoff": self.stage,
        }
        cloud = Mock(project="demo-project")
        for resource in ("check_lease", "verify", "verify_cache_disk"):
            self.enterContext(patch.object(lifecycle.leases, resource))
        for check in ("check_isolation", "verify_gpu", "verify_bucket"):
            self.enterContext(patch.object(regional, check))
        self.enterContext(
            patch.object(lifecycle.leases, "resources", return_value=(vm, {}))
        )
        self.enterContext(patch.object(lifecycle, "owner_id", return_value="a" * 32))
        self.enterContext(
            patch.object(lifecycle, "ssh_route", return_value=(["ssh"], []))
        )
        self.enterContext(patch.object(lifecycle, "local_name", return_value=None))
        self.enterContext(patch.object(publisher, "finish", side_effect=AssertionError))
        save = self.enterContext(patch.object(lifecycle.leases, "save"))
        remote = self.enterContext(patch.object(lifecycle.subprocess, "run"))
        remote.return_value.returncode = 0
        for invalid in (
            "saved · abc · GitHub pending abc",
            result.split(" · handoff ")[0],
            result.replace("GCS only", "unverified"),
            "partial · " + result,
        ):
            remote.return_value.stdout = invalid
            with self.assertRaisesRegex(RuntimeError, "release cancelled"):
                lifecycle.save_before_release(cloud, record, vm["name"])
            save.assert_not_called()
            self.assertNotIn("operation", self.stage)

        remote.return_value.stdout = result
        lifecycle.save_before_release(cloud, record, vm["name"])
        self.assertIn("seal /usr/bin/env VP_SUBMITTED=1", str(remote.call_args))
        save.assert_called_once_with(record)
        self.assertEqual(self.stage["save_id"], result.split(" · ")[1])
        self.assertEqual(self.stage["operation"], self.operation)
        self.stage.pop("save_id")
        with self.assertRaisesRegex(RuntimeError, "recovery ID"):
            lifecycle.save_before_release(cloud, record, vm["name"])

    def test_empty_handoff_preserves_source_but_blocks_release(self):
        self.publish.return_value = regional.empty_receipt(self.stage["bucket"])
        with self.assertRaisesRegex(RuntimeError, "no VIPER handoff"):
            preempt.save_project("demo", remote=True)
        self.assertTrue(self.archive.is_file())

    def test_submitted_saves_keep_the_branch_unchanged_outside_seal(self):
        del os.environ["VP_HANDOFF"], os.environ["VP_SUBMITTED"]
        self.publish.return_value = "VIPER complete"
        with patch.object(preempt.git_sync.Sync, "prepare", side_effect=AssertionError):
            for mode in (
                {"remote": True},
                {"automatic": True},
                {"automatic": True, "emergency": True},
            ):
                with self.subTest(mode=mode):
                    self.source.write_text(str(mode))
                    result = preempt.save_project("demo", **mode)
                    self.assertIn("saved · ", result)
                    self.assertNotIn("GitHub", result)
                    self.assertFalse((self.root / "pending-github").exists())
                    self.assertEqual(git(self.repo, "rev-parse", "HEAD"), self.revision)

    def test_rejects_changed_or_missing_submitted_binding_during_seal(self):
        marker = self.root / "launch-submitted"
        marker.write_text("vp-stage-" + "b" * 32)
        with self.assertRaisesRegex(RuntimeError, "worker binding"):
            preempt.save_project("demo", remote=True)
        marker.unlink()
        with self.assertRaisesRegex(RuntimeError, "handoff differs"):
            preempt.save_project("demo", remote=True)
        self.publish.assert_not_called()

    def test_only_the_verified_regional_lake_link_is_disposable(self):
        home = self.repo.parent / "home-test"
        target = home / ".vp/current/lean/project-lake/source/lean/.lake"
        target.mkdir(parents=True)
        link = self.repo / "lean/.lake"
        link.parent.mkdir(exist_ok=True)
        policy = Path(__file__).resolve().parents[1] / ".gitignore"
        (self.repo / ".git/info/exclude").write_text(policy.read_text())
        link.symlink_to(target)
        self.assertNotIn("lean/.lake", recovery.untracked(self.repo))
        with patch.object(Path, "home", return_value=home):
            self.assertEqual(recovery.new_sources(self.repo, {})[1], 1)
            (home / ".vp/runtime-ready.json").write_text(json.dumps({
                "verified": True, "layers": {"lean/project-lake": "c" * 64}
            }))
            self.assertEqual(recovery.new_sources(self.repo, {})[1], 0)
            link.unlink()
            link.symlink_to(home)
            self.assertEqual(recovery.new_sources(self.repo, {})[1], 1)
            link.unlink()
            link.touch()
            self.assertEqual(recovery.new_sources(self.repo, {})[1], 1)
            link.unlink()
            link.mkdir()
            self.assertEqual(recovery.new_sources(self.repo, {})[1], 0)
            link.rmdir()
            link.touch()
            git(self.repo, "add", "-f", "lean/.lake")
            self.assertEqual(recovery.new_sources(self.repo, {})[1], 0)
