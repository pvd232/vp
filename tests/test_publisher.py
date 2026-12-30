"""Exercise private recovery with real Git objects and no network or credentials."""

import base64
import hashlib
import io
import os
import subprocess
from contextlib import redirect_stdout
from unittest.mock import Mock, patch

from tests.test_worker import WorkerCase, git
from vp import git_sync, lifecycle, preempt, publisher, recovery, restore


class PrivatePublisher(WorkerCase):
    def setUp(self):
        super().setUp()
        origin = "https://github.com/example/demo.git"
        git(self.repo, "remote", "add", "origin", origin)
        self.launcher = self.root / "launcher"
        git(self.root, "clone", "-q", self.repo, self.launcher)
        git(self.launcher, "remote", "set-url", "origin", origin)
        (self.root / "private-project").touch()
        (self.root / "launch-bucket").write_text("original-bucket")
        self.record = {
            "name": "vp-cpu-1-2",
            "branch": "main",
            "revision": self.revision,
            "repository_id": restore.repository_id(origin, "demo", "main"),
            "network": {"private_google_access": True},
        }
        self.worker = self._recovery_client(self.record["repository_id"])
        self.cloud = Mock(
            account="launcher", service_account="worker", project="demo-project"
        )
        self.cloud.call.side_effect = self.storage
        self.enterContext(
            patch.object(publisher.ownership, "owner_id", return_value="a" * 32)
        )
        self.enterContext(patch.object(publisher.project, "verify_bucket"))
        self.enterContext(
            patch.object(publisher.project, "project_number", return_value="123")
        )
        self.enterContext(
            patch.object(publisher.buckets, "checkout", return_value="original-bucket")
        )
        self.enterContext(patch.object(preempt, "publications", return_value=""))
        self.notify = self.enterContext(patch.object(preempt, "notify"))
        self.enterContext(
            patch.object(git_sync, "_transport", side_effect=AssertionError)
        )
        self.original_transport = publisher._github
        self.github = self.enterContext(
            patch.object(publisher, "_github", side_effect=self.transport)
        )
        self.run_command = subprocess.run
        self.enterContext(patch.object(subprocess, "run", side_effect=self.command))
        self.tip = None
        self.wrong_tip = False
        (self.repo / "file").write_text("edited")
        (self.repo / "extra.py").write_text("x=1")

    def command(self, args, **kwargs):
        if args[0] == "git":
            self.assertNotIn("push", args)
            return self.run_command(args, **kwargs)
        self.assertEqual(args[:3], ["gcloud", "storage", "cp"])
        if "--quiet" in args:
            self.assertEqual(
                args[-2], "gs://original-bucket/" + self.item["name"] + "#17"
            )
            args[-1].write_bytes(self.data)
        else:
            self.data = args[-2].read_bytes()
            attrs = dict(
                pair.split("=", 1)
                for flag in args
                if str(flag).startswith("--custom-metadata=")
                for pair in flag.split("=", 1)[1].split(",")
            )
            self.item = {
                "name": args[-1].split("/", 3)[-1],
                "generation": "17",
                "metageneration": "2",
                "size": len(self.data),
                "metadata": attrs,
                "md5Hash": base64.b64encode(
                    hashlib.md5(self.data, usedforsecurity=False).digest()
                ).decode(),
            }
            self.worker.call.return_value = self.item
        return subprocess.CompletedProcess(args, 0)

    def storage(self, url, method="GET", body=None):
        if method == "PATCH":
            self.assertTrue(
                url.endswith("?ifGenerationMatch=17&ifMetagenerationMatch=2")
            )
            saved = self.item["metadata"]["vp-head"]
            if self.tip != saved:
                git(self.repo, "merge-base", "--is-ancestor", saved, self.tip)
            self.item["metadata"].update(body["metadata"])
        if "/o?" in url:
            return {"items": [self.item]}
        return self.item

    def transport(self, repo, slug, action, *args):
        self.assertEqual(slug, "example/demo")
        if action == "fetch":
            if args[-1] == "refs/heads/main":
                return recovery._git(
                    repo,
                    "fetch",
                    "--no-tags",
                    self.repo,
                    args[-1],
                    env={"GIT_ALLOW_PROTOCOL": "file"},
                )
            self.assertEqual(args[-1], self.revision)
            return recovery._git(
                repo,
                "fetch",
                "--no-tags",
                self.launcher,
                self.revision,
                env={"GIT_ALLOW_PROTOCOL": "file"},
            )
        if action == "push":
            self.tip, ref = args[-1].split(":")
            self.assertEqual(ref, "refs/heads/main")
            self.assertEqual(git(repo, "show", self.tip + ":extra.py"), "x=1")
            self.assertEqual(git(repo, "show", self.tip + ":file"), "edited")
            return b""
        self.assertEqual(action, "ls-remote")
        if self.tip is None:
            return b""
        return b"wrong" if self.wrong_tip else f"{self.tip}\trefs/heads/main\n".encode()

    def assert_history_blocked(self):
        message = preempt.save_here(instance_id="42")
        self.tip = self.revision
        with self.assertRaisesRegex(ValueError, "credential"):
            publisher.finish(self.cloud, self.record, message)
        self.assertEqual(self.tip, self.revision)
        self.assertEqual(self.item["metadata"]["vp-publish"], "pending")
        self.assertNotIn("push", [call.args[2] for call in self.github.call_args_list])

    def test_committed_env_never_reaches_push(self):
        (self.repo / ".env").write_text("EXAMPLE=fixture")
        git(self.repo, "add", "-f", ".env")
        git(self.repo, "commit", "-qm", "worker settings")
        self.assert_history_blocked()

    def test_local_env_never_reaches_push(self):
        (self.repo / ".env.local").write_text("EXAMPLE=fixture")
        git(self.repo, "add", "-f", ".env.local")
        git(self.repo, "commit", "-qm", "local settings")
        self.assert_history_blocked()

    def test_removed_env_in_intermediate_commit_never_reaches_push(self):
        (self.repo / ".env").write_text("EXAMPLE=fixture")
        git(self.repo, "add", "-f", ".env")
        git(self.repo, "commit", "-qm", "worker settings")
        git(self.repo, "rm", "-q", ".env")
        git(self.repo, "commit", "-qm", "remove settings")
        self.assert_history_blocked()

    def test_merged_and_reverted_credential_never_reaches_push(self):
        git(self.repo, "switch", "-qc", "topic")
        (self.repo / "sample.txt").write_text("password=fixture")
        git(self.repo, "add", "sample.txt")
        git(self.repo, "commit", "-qm", "temporary edit")
        git(self.repo, "rm", "-q", "sample.txt")
        git(self.repo, "commit", "-qm", "remove edit")
        git(self.repo, "switch", "-q", "main")
        git(self.repo, "merge", "--no-ff", "-qm", "merge topic", "topic")
        git(self.repo, "branch", "-d", "topic")
        self.assert_history_blocked()

    def test_pending_ancestor_is_verified_without_push(self):
        preempt.save_here(automatic=True)
        ident = restore.recovery_id(self.item["name"])
        git(self.repo, "commit", "--allow-empty", "-qm", "newer save")
        self.tip = git(self.repo, "rev-parse", "HEAD")
        with redirect_stdout(io.StringIO()) as output:
            publisher.run(self.cloud, self.launcher, ident)
        self.assertIn("already published", output.getvalue())
        self.assertEqual(self.item["metadata"]["vp-publish"], "verified")
        self.assertEqual(
            [call.args[2] for call in self.github.call_args_list],
            ["ls-remote", "fetch", "ls-remote"],
        )
        self.assertEqual(git(self.launcher, "rev-parse", "HEAD"), self.revision)

    def test_divergent_or_moving_branch_stays_pending(self):
        preempt.save_here(automatic=True)
        ident = restore.recovery_id(self.item["name"])
        git(self.repo, "commit", "--amend", "-qm", "other history")
        self.tip = git(self.repo, "rev-parse", "HEAD")
        with self.assertRaisesRegex(RuntimeError, "divergent"):
            publisher.run(self.cloud, self.launcher, ident)
        git(self.repo, "commit", "--allow-empty", "-qm", "moved during fetch")
        with self.assertRaisesRegex(RuntimeError, "changed during save"):
            publisher.run(self.cloud, self.launcher, ident)
        self.assertEqual(self.item["metadata"]["vp-publish"], "pending")
        self.assertNotIn("push", [call.args[2] for call in self.github.call_args_list])

    def test_spot_retry_without_worker(self):
        result = preempt.save_here(automatic=True, emergency=True)
        ident = restore.recovery_id(self.item["name"])
        self.assertIn("GitHub pending " + ident, result)
        self.assertNotIn("pushed", str(self.notify.call_args_list))
        self.assertIn("GitHub pending", lifecycle.save_notifications("status"))
        self.assertIn("unchanged", preempt.save_here(automatic=True))
        self.github.assert_not_called()
        head = git(self.repo, "rev-parse", "HEAD")
        self.repo.rename(self.root / "gone")
        with redirect_stdout(io.StringIO()) as output:
            publisher.run(self.cloud, self.launcher)
            self.assertIn(ident, output.getvalue())
            self.wrong_tip = True
            with self.assertRaisesRegex(RuntimeError, "changed during save"):
                publisher.run(self.cloud, self.launcher, ident)
            self.assertEqual(self.item["metadata"]["vp-publish"], "pending")
            self.wrong_tip = False
            publisher.run(self.cloud, self.launcher, ident)
            self.assertEqual(self.tip, head)
            self.assertNotIn("GitHub pending", lifecycle.save_notifications("status"))
            self.assertEqual(self.item["metadata"]["vp-publish"], "verified")
            self.assertEqual(git(self.launcher, "rev-parse", "HEAD"), self.revision)

    def test_manual_after_autosave_reuses_archive_and_rechecks_edits(self):
        preempt.save_here(automatic=True)
        key = self.item["name"]
        message = preempt.save_here(instance_id="42")
        self.github.assert_not_called()
        self.assertEqual(key, self.item["name"])
        self.assertIn("pushed", publisher.finish(self.cloud, self.record, message))
        ident = restore.recovery_id(self.item["name"])
        (self.repo / "file").write_text("late")
        with self.assertRaisesRegex(RuntimeError, "changed"):
            preempt.confirm_save("42", ident)
        (self.repo / "file").write_text("edited")
        preempt.confirm_save("42", ident)
        self.assertFalse((self.root / "pending-github").exists())

    def test_new_save_after_local_commit_replays_bundle(self):
        git(self.repo, "add", ".")
        git(self.repo, "commit", "-qm", "worker commit")
        result = preempt.save_here(instance_id="42")
        self.assertIn("pushed", publisher.finish(self.cloud, self.record, result))
        self.assertEqual(self.tip, git(self.repo, "rev-parse", "HEAD"))

    def test_partial_and_changed_origin_preserve_gcs_without_publishing(self):
        (self.repo / "large.bin").write_bytes(b"untracked")
        result = preempt.save_here(instance_id="42")
        self.assertTrue(result.startswith("partial · saved"))
        self.assertNotIn("vp-publish", self.item["metadata"])
        self.assertEqual(git(self.repo, "rev-parse", "HEAD"), self.revision)
        git(self.repo, "remote", "remove", "origin")
        with self.assertRaisesRegex(RuntimeError, "origin differs"):
            preempt.save_here(instance_id="42")
        self.assertTrue(self.data)
        self.assertNotIn("vp-publish", self.item["metadata"])
        self.github.assert_not_called()

    def test_side_branch_never_probes_github_from_private_worker(self):
        git(self.repo, "switch", "-qc", "side")
        git(self.repo, "commit", "--allow-empty", "-qm", "side work")
        git(self.repo, "switch", "-q", "main")
        with self.assertRaisesRegex(ValueError, "refs/heads/side"):
            preempt.save_here(instance_id="42")
        self.github.assert_not_called()

    def test_mismatch_and_corruption_fail_closed(self):
        message = preempt.save_here(instance_id="42")
        for invalid in (
            message.replace("example/demo", "example/other"),
            message.replace("main", "topic"),
        ):
            with self.assertRaises(ValueError):
                publisher.finish(self.cloud, self.record, invalid)
        self.data = b"x" + self.data[1:]
        with self.assertRaisesRegex(ValueError, "integrity"):
            publisher.finish(self.cloud, self.record, message)
        self.github.assert_not_called()

    def test_unrelated_commit_metadata_cannot_override_the_replayed_tree(self):
        message = preempt.save_here(instance_id="42")
        self.item["metadata"]["vp-commit"] = base64.urlsafe_b64encode(
            recovery._git(self.launcher, "cat-file", "commit", self.revision)
        ).decode()
        with self.assertRaisesRegex(ValueError, "differs from verified recovery"):
            publisher.finish(self.cloud, self.record, message)
        self.assertIsNone(self.tip)
        self.assertEqual(self.item["metadata"]["vp-publish"], "pending")

    def test_private_release_requires_final_confirmation(self):
        message = preempt.save_here(instance_id="42")
        vm = {"name": self.record["name"], "status": "RUNNING", "id": "42"}

        def dispatch(args, **kwargs):
            if args[0] != "ssh":
                return self.command(args, **kwargs)
            self.assertIn("-a", args)
            if "--confirm-save" in str(args):
                self.assertEqual(self.item["metadata"]["vp-publish"], "verified")
                preempt.confirm_save("42", restore.recovery_id(self.item["name"]))
                return Mock(returncode=0, stdout="verified")
            return Mock(returncode=0, stdout=message)

        with (
            patch.object(lifecycle, "ssh_route", return_value=(["ssh"], ["-a"])),
            patch.object(subprocess, "run", side_effect=dispatch),
        ):
            result = lifecycle.save_one(self.cloud, vm, record=self.record)
        self.assertIn("pushed", result)
        self.assertNotIn("pending", result)
        self.assertFalse((self.root / "pending-github").exists())
        self.assertIn("unchanged", preempt.save_here(automatic=True))

    def test_private_release_blocks_unverified_publication(self):
        message = preempt.save_here(instance_id="42")
        vm = {"name": self.record["name"], "status": "RUNNING", "id": "42"}
        self.cloud.settings.ssh_forward_agent = True
        with (
            patch.object(lifecycle.leases, "check_lease"),
            patch.object(lifecycle.leases, "resources", return_value=(vm, {})),
            patch.object(lifecycle.leases, "verify"),
            patch.object(lifecycle.leases, "verify_cache_disk"),
            patch.object(lifecycle, "ssh_route", return_value=(["ssh"], ["-a"])),
            patch.object(
                subprocess, "run", return_value=Mock(returncode=0, stdout=message)
            ) as ssh,
            patch.object(publisher, "finish", side_effect=RuntimeError("offline")),
            self.assertRaisesRegex(RuntimeError, "release cancelled.*GitHub pending"),
        ):
            lifecycle.save_before_release(
                self.cloud, dict(self.record, zone="zone"), vm["name"]
            )
        self.assertIn("-a", ssh.call_args.args[0])
        self.assertNotIn("-A", ssh.call_args.args[0])

    def test_launcher_uses_only_gh_profile(self):
        with (
            patch.dict(os.environ, {"GH_TOKEN": "other", "SSH_AUTH_SOCK": "/agent", "GH_CONFIG_DIR": str(self.root / ".config/gh-agent")}),
            patch.object(
                subprocess, "run", return_value=Mock(returncode=0, stdout=b"example")
            ) as gh,
            patch.object(publisher, "_git") as execute,
        ):
            self.original_transport(
                self.launcher, "example/demo", "ls-remote", "refs/heads/main"
            )
            env = gh.call_args.kwargs["env"]
            self.assertEqual(env["GH_CONFIG_DIR"], str(self.root / ".config/gh-agent"))
            self.assertNotIn("GH_TOKEN", env)
            self.assertNotIn("SSH_AUTH_SOCK", env)
            self.assertIn("https://github.com/example/demo.git", execute.call_args.args)
            self.assertEqual(
                execute.call_args.kwargs["env"]["GIT_ALLOW_PROTOCOL"], "https"
            )
            gh.return_value.returncode = 1
            with self.assertRaises(RuntimeError):
                self.original_transport(
                    self.launcher, "example/demo", "fetch", self.revision
                )
            execute.assert_called_once()
