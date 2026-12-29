"""Exercise the worker payload, checkout and recovery without cloud access."""

import base64
import hashlib
import io
import json
import os
import runpy
import shlex
import shutil
import subprocess
import tarfile
import tempfile
import unittest
from contextlib import redirect_stdout
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

from vp import (
    capacity_advisor,
    config,
    leases,
    preempt,
    recovery,
    restore,
    worker,
)


def git(repo, *args):
    """Use local test repositories and capture Git's output."""
    return subprocess.check_output(["git", "-C", repo, *args], text=True).strip()


class WorkerCase(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.enterContext(
            patch.dict(
                os.environ,
                {
                    "GIT_ALLOW_PROTOCOL": "file",
                    "GIT_CONFIG_GLOBAL": str(self.root / "global"),
                    "GIT_CONFIG_NOSYSTEM": "1",
                    "GIT_TERMINAL_PROMPT": "0",
                },
            )
        )
        self.repo = self.root / "projects" / "demo"
        self.repo.mkdir(parents=True)
        git(self.repo, "init", "-q", "-b", "main")
        git(self.repo, "config", "user.name", "Dana O'Neil")
        git(self.repo, "config", "user.email", "dana@example.invalid")
        (self.repo / "file").write_text("committed\n")
        self.config = self.repo / "viper.toml"
        self.config.write_text(
            '[viper_cloud]\nprovider="gcs"\nbucket="original-bucket"'
        )
        git(self.repo, "add", ".")
        git(self.repo, "commit", "-qm", "launch")
        self.revision = git(self.repo, "rev-parse", "HEAD")
        (self.root / "launch-revision").write_text(self.revision)
        (self.root / "launch-branch").write_text("main")
        (self.root / "launch-project").write_text("demo")
        self.enterContext(patch.object(preempt, "ROOT", self.root))
        self.enterContext(patch.object(Path, "home", return_value=self.root))

    def _install(self, source, *, compressed=False, transport=None):
        """Run the actual remote command in a temporary HOME with synthetic SSH."""
        home = self.root / "worker"
        home.mkdir()
        settings = config.Settings(
            project="demo-project",
            account="host@example.invalid",
            regions=("us-west1",),
            workflow_region="us-west1",
            nat="existing",
        )
        vm = {"name": "vp-cpu-1-2", "model": "STANDARD"}
        sudo = """echo "$*" >> "$HOME/sudo.log"
if [ "$2" = tee ]; then cat > "$HOME/${3##*/}"; fi"""
        for name, command in (("hostname", "echo " + vm["name"]), ("sudo", sudo)):
            path = home / name
            path.write_text("#!/bin/sh\n" + command + "\n")
            path.chmod(0o700)
        if transport:
            transport(home)
        archive = worker.package(self.root, source)
        with tarfile.open(archive) as payload:
            self.assertIn("vp/nat.yaml", payload.getnames())
            self.assertIn("vp/environment.py", payload.getnames())
            self.assertIn("vp/config.py", payload.getnames())
            member = "source.bundle.zst" if compressed else "source.bundle"
            if source and source.fetch_url:
                self.assertFalse(source.bundle.exists())
                self.assertNotIn("source.bundle", payload.getnames())
                self.assertNotIn("source.bundle.zst", payload.getnames())
                member = "source.url"
            self.assertEqual(member in payload.getnames(), source is not None)
            if compressed:
                self.assertLess(
                    payload.getmember(member).size, source.bundle.stat().st_size
                )
            self.assertFalse(
                any(
                    "/.git" in name or "config.toml" in name
                    for name in payload.getnames()
                )
            )
        host = (vm, ["ssh"], ["--", "-a", "-T"])
        with patch.object(worker.progress, "run_setup") as run:
            worker.install(
                host,
                archive,
                source,
                cloud=Mock(settings=settings),
                seed=False,
                match="fallback",
            )
        args = run.call_args.args[0]
        self.assertEqual(args[-3:], ["--", "-a", "-T"])
        command = args[1].removeprefix("--command=")
        self.assertNotIn(settings.account, command)
        if source and source.bucket:
            # Execute the shipped probe with local Python and simulated GCS responses.
            probe = "/usr/bin/python3 -IB vp/preempt.py --check-bucket"
            self.assertIn(probe + " " + source.bucket, command)
            (home / "probe.py").write_text("""
import sys, runpy
from unittest.mock import Mock
sys.path.insert(0, ".")
from vp import cloud, metadata, project
metadata.worker_project_number = lambda client: "123"
cloud.Cloud = Mock()
cloud.Cloud.return_value.call.side_effect = [
    {"name": sys.argv[2], "projectNumber": "123", "iamConfiguration": {
        "uniformBucketLevelAccess": {"enabled": True},
        "publicAccessPrevention": "enforced"}},
    {"permissions": project.RECOVERY_PERMISSIONS},
]
runpy.run_path("vp/preempt.py", run_name="__main__")
""")
            command = command.replace(
                probe, 'python3 -IB "$HOME/probe.py" --check-bucket'
            )
        with archive.open("rb") as data:
            result = subprocess.run(
                ["bash", "-c", command],
                cwd=home,
                env=dict(
                    os.environ,
                    HOME=str(home),
                    PATH=str(home) + os.pathsep + os.environ["PATH"],
                ),
                stdin=data,
                capture_output=True,
                text=True,
                check=False,
            )
        self.assertFalse((home / "tools/vp/source.bundle").exists())
        self.assertFalse((home / "tools/vp/source.bundle.zst").exists())
        self.assertFalse((home / "tools/vp/recovery.tar.gz").exists())
        with (
            patch.object(Path, "home", return_value=home),
            patch.object(config, "_context", side_effect=AssertionError),
        ):
            nested = config.resolve()
        self.assertEqual(nested.project, settings.project)
        self.assertEqual(nested.account, settings.service_account)
        self.assertEqual(nested.regions, settings.regions)
        self.assertEqual(nested.nat, "existing")
        executable = home / ".local/bin/vp"
        self.assertEqual(executable.resolve(), home / "tools/vp/vp/cli.py")
        self.assertTrue(os.access(executable, os.X_OK))
        return home, result

    def _recovery_client(self, repository="b" * 32):
        """Attach a test worker identity and leave the upload command to the test."""
        client = self.enterContext(patch.object(preempt, "Cloud")).return_value
        account = "worker@example.invalid"
        client.account = client.service_account = account
        client.project = "demo-project"
        values = {
            "instance/service-accounts/default/email": account,
            "project/project-id": client.project,
            "project/numeric-project-id": "123",
            "instance/name": "vp-cpu-1-2",
            "instance/attributes/vp-owner": "a" * 32,
            "instance/attributes/vp-repository": repository,
            "instance/id": "42",
        }
        self.enterContext(
            patch.object(
                preempt, "metadata", side_effect=lambda name: (values[name], None)
            )
        )
        self.enterContext(patch("vp.metadata.read", preempt.metadata))
        self.enterContext(patch.object(preempt, "verify_bucket"))
        return client


class GitWorker(WorkerCase):
    def test_preview_reads_the_commit_without_writing_a_bundle(self):
        (self.repo / "file").write_text("edited")
        source = worker.prepare(self.repo, "main", self.root)
        self.assertEqual(source.revision, self.revision)
        self.assertEqual(source.bucket, "original-bucket")
        self.assertTrue(source.dirty)
        self.assertFalse(source.bundle.exists())
        self.assertEqual(git(self.root / "source", "show", "HEAD:file"), "committed")

    def test_nested_checkout_fallback_is_bounded_and_unambiguous(self):
        path = self.root / "Developer" / "code" / "demo"
        path.parent.mkdir(parents=True)
        self.repo.rename(path)
        self.assertEqual(worker.checkout("demo"), path.resolve())
        (self.root / "Developer/other/demo/.git").mkdir(parents=True)
        with self.assertRaisesRegex(ValueError, "Several checkouts"):
            worker.checkout("demo")

    def test_dirty_local_checkout_only_sends_committed_branch(self):
        git(
            self.repo, "remote", "add", "origin", "https://token@host.invalid/user/demo"
        )
        git(self.repo, "switch", "-qc", "work")
        self.config.write_text('bucket="other-bucket"')
        git(self.repo, "commit", "-qam", "different branch")
        (self.repo / "file").write_text("staged")
        git(self.repo, "add", "file")
        (self.repo / "file").write_text("unstaged")
        (self.repo / "private").write_text("local")
        source = worker.prepare("demo", "main", self.root)
        self.assertTrue(source.dirty)
        self.assertEqual(source.origin, "")
        self.assertEqual(source.bucket, "original-bucket")
        self.assertEqual(source.revision, self.revision)
        self.assertEqual(
            git(self.root, "bundle", "list-heads", worker.ensure_source_bundle(source)),
            self.revision + " refs/heads/main",
        )
        copy = self.root / "copy"
        git(self.root, "clone", "-q", "-b", "main", source.bundle, copy)
        self.assertEqual((copy / "file").read_text(), "committed\n")
        self.assertFalse((copy / "private").exists())
        self.assertNotIn("token", git(copy, "config", "--local", "--list"))

    def test_private_remote_resolves_locally_and_pins_branch(self):
        url = "git@git.example.invalid:team/demo.git"
        git(self.root, "config", "--global", f"url.{self.repo.as_uri()}.insteadOf", url)
        source = worker.prepare(url, None, self.root)
        self.assertEqual(
            (source.name, source.branch, source.origin), ("demo", "main", url)
        )
        self.assertEqual(source.revision, self.revision)
        self.assertFalse(source.dirty)
        self.assertTrue(worker.ensure_source_bundle(source).is_file())

    def test_github_borrows_matching_objects_but_remote_selects_the_commit(self):
        url = "git@github.com:Team/demo.git"
        git(self.repo, "remote", "add", "origin", "https://github.com/team/demo")
        remote = self.root / "server"
        git(self.root, "clone", "-q", self.repo, remote)
        git(self.root, "config", "--global", f"url.{remote.as_uri()}.insteadOf", url)
        (self.repo / "file").write_text("local only")
        trace = self.root / "packets"
        with patch.dict(os.environ, GIT_TRACE_PACKET=str(trace)):
            source = worker.prepare(url, None, self.root)
        self.assertNotIn("want ", trace.read_text())
        self.assertEqual((source.origin, source.revision), (url, self.revision))
        self.assertFalse((self.root / "source/objects/info/alternates").exists())
        git(remote, "switch", "-qc", "experiment")
        (remote / "file").write_text("remote change")
        git(
            remote,
            "-c",
            "user.name=Test",
            "-c",
            "user.email=t@example.org",
            "commit",
            "-qam",
            "new tip",
        )
        other = self.root / "next"
        other.mkdir()
        latest = worker.prepare(url, "experiment", other)
        self.assertEqual(latest.revision, git(remote, "rev-parse", "HEAD"))
        self.repo.rename(self.root / "moved")
        git(
            other,
            "clone",
            "-q",
            "-b",
            latest.branch,
            worker.ensure_source_bundle(latest),
            "copy",
        )
        self.assertEqual((other / "copy/file").read_text(), "remote change")
        self.assertEqual(git(other / "copy", "rev-parse", "HEAD^"), self.revision)

    def test_ignores_unrelated_ambiguous_and_partial_references(self):
        url = "git@github.com:team/demo.git"
        git(self.repo, "remote", "add", "origin", "git@github.com:fork/demo.git")
        self.assertIsNone(worker._reference("demo", url))
        git(self.repo, "remote", "set-url", "origin", url)
        self.assertEqual(worker._reference("demo", url), self.repo)
        git(self.repo, "config", "remote.origin.promisor", "true")
        self.assertIsNone(worker._reference("demo", url))
        git(self.repo, "config", "--unset", "remote.origin.promisor")
        (self.root / "Developer/demo/.git").mkdir(parents=True)
        self.assertIsNone(worker._reference("demo", url))

    @unittest.skipUnless(shutil.which("zstd"), "optional zstd unavailable")
    def test_compressed_transfer_preserves_full_checkout(self):
        # Repetition beyond Git's deflate window.
        data = os.urandom(4 * 1024**2) * 2
        (self.repo / "file").write_bytes(data)
        git(self.repo, "commit", "-qam", "large file")
        source = worker.prepare(self.repo, "main", self.root)
        with (
            patch("vp.worker.shutil.which", return_value=None),
            tarfile.open(worker.package(self.root, source)) as payload,
        ):
            self.assertIn("source.bundle", payload.getnames())
        home, result = self._install(source, compressed=True)
        self.assertEqual(result.returncode, 0, result.stderr)
        repo = home / "projects/demo"
        self.assertEqual((repo / "file").read_bytes(), data)
        self.assertEqual(git(repo, "rev-parse", "HEAD^"), self.revision)

    def _direct_checkout(self, private):
        # Keep all network traffic offline. For SSH, let Git invoke the actual
        # deploy-key command with a test endpoint serving git-upload-pack.
        origin = "git@github.com:team/demo.git"
        https = "https://github.com/team/demo.git"
        git(self.repo, "remote", "add", "origin", origin)
        source = worker.prepare(self.repo, "main", self.root)
        git(self.repo, "commit", "-q", "--allow-empty", "-m", "later")

        def transport(home):
            if private:
                key = home / ".ssh/vp-save"
                key.parent.mkdir()
                key.touch(mode=0o600)
                tool = home / "ssh"
                script = f"""
case "$*" in
  *StrictHostKeyChecking=yes*IdentitiesOnly=yes*IdentityAgent=none*"$HOME/.ssh/vp-save"*git@github.com*team/demo.git*) ;;
  *) exit 1 ;;
esac
exec git-upload-pack {shlex.quote(str(self.repo))}
"""
            else:
                tool = home / "git"
                script = f"""
if [ "$GIT_ALLOW_PROTOCOL" = https ]; then
    test -z "$GIT_SSH_COMMAND" || exit 1
    export GIT_ALLOW_PROTOCOL=file
    exec {shlex.quote(shutil.which("git"))} -c url.{self.repo.as_uri()}.insteadOf={https} "$@"
fi
exec {shlex.quote(shutil.which("git"))} "$@"
"""
            tool.write_text("#!/bin/sh\n" + script)
            tool.chmod(0o700)

        with patch.object(worker, "ensure_source_bundle", side_effect=AssertionError):
            home, result = self._install(
                replace(source, fetch_url=origin if private else https),
                transport=transport,
            )
        self.assertEqual(result.returncode, 0, result.stderr)
        repo = home / "projects/demo"
        self.assertEqual(git(repo, "rev-parse", "HEAD"), self.revision)
        self.assertEqual(git(repo, "rev-parse", "@{u}"), self.revision)
        self.assertEqual(git(repo, "config", "--get", "remote.origin.url"), origin)
        self.assertFalse((home / "tools/vp/source.url").exists())

    def test_public_fetch_pins_history_without_bundle(self):
        self._direct_checkout(False)

    def test_private_fetch_pins_history_without_bundle(self):
        self._direct_checkout(True)

    def test_fetch_requires_an_exact_public_or_authenticated_tip(self):
        origin = "git@github.com:team/demo.git"
        git(self.repo, "remote", "add", "origin", origin)
        source = worker.prepare(self.repo, "main", self.root)
        with (
            patch("vp.worker.subprocess.run") as request,
            patch("vp.git_access._probe") as api,
        ):
            request.return_value.returncode = 0
            request.return_value.stdout = b"different\trefs/heads/main\n"
            self.assertIsNone(worker.fetch_url(source))
            request.return_value.stdout = (
                f"{source.revision}\trefs/heads/main\n".encode()
            )
            self.assertEqual(
                worker.fetch_url(source), "https://github.com/team/demo.git"
            )
            self.assertEqual(
                request.call_args.kwargs["env"]["GIT_CONFIG_GLOBAL"], os.devnull
            )
            api.assert_not_called()
            request.return_value.returncode = 128
            api.return_value = (source.revision, "")
            self.assertEqual(worker.fetch_url(source), origin)
            request.side_effect = subprocess.TimeoutExpired("git", 10)
            self.assertEqual(worker.fetch_url(source), origin)
            api.return_value = (None, "unknown")
            self.assertIsNone(worker.fetch_url(source))
            api.return_value = ("b" * 40, "")
            self.assertIsNone(worker.fetch_url(source))
        self.assertFalse(source.bundle.exists())
        home, result = self._install(source)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(
            git(home / "projects/demo", "rev-parse", "HEAD"), self.revision
        )

    def test_fetch_rejects_a_different_repository_before_connecting(self):
        source = worker.prepare(self.repo, "main", self.root)
        _, result = self._install(
            replace(
                source,
                origin="git@github.com:team/demo.git",
                fetch_url="git@github.com:team/another.git",
            )
        )
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("GitHub fetch URL differs", result.stderr)

    def test_private_fetch_never_uses_an_unrelated_key_or_agent(self):
        url = "git@github.com:team/demo.git"
        source = worker.prepare(self.repo, "main", self.root)
        source = replace(source, origin=url, fetch_url=url)
        home, result = self._install(source)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("Missing or unsafe worker deploy key", result.stderr)
        self.assertFalse((home / "tools/vp/source.url").exists())

    def test_rejects_unsafe_url_tag_and_ambiguous_name(self):
        for value in (
            "https://token@git.invalid/demo",
            "https://git.invalid/demo?auth=token",
            "ssh://git:password@host.invalid/repo",
            "ext::command",
        ):
            with self.subTest(value=value), self.assertRaises(ValueError):
                worker.checkout(value)
        for value in (
            "ssh://git@git.invalid:2222/a/repo.git",
            "https://git.invalid/a/repo",
        ):
            self.assertEqual(worker.checkout(value), value)
        (self.root / "Developer/demo/.git").mkdir(parents=True)
        with self.assertRaisesRegex(ValueError, "Several checkouts"):
            worker.checkout("demo")
        with self.assertRaisesRegex(ValueError, "Invalid project branch"):
            worker.prepare(self.repo, "--help", self.root)
        git(self.repo, "tag", "version")
        with self.assertRaisesRegex(ValueError, "branch"):
            worker.prepare(self.repo, "version", self.root)

    def test_shell_installs_git_identity_with_pinned_commit(self):
        url = "git@host.invalid:team/demo.git"
        git(self.repo, "remote", "add", "origin", url)
        source = worker.prepare(self.repo, None, self.root)
        home, result = self._install(source)
        self.assertEqual(result.returncode, 0, result.stderr)
        repo = home / "projects/demo"
        self.assertEqual(git(repo, "rev-parse", "HEAD"), source.revision)
        self.assertEqual(git(repo, "config", "--local", "user.name"), "Dana O'Neil")
        self.assertEqual(
            git(repo, "config", "--local", "user.email"), "dana@example.invalid"
        )
        self.assertEqual(git(repo, "remote", "get-url", "origin"), url)
        self.assertIn("VIPER bucket · gs://original-bucket", result.stdout)
        self.assertIn("Automatic saves · every 5 minutes", result.stdout)
        unit = (home / "vp-autosave.service").read_text()
        self.assertIn("User=" + subprocess.check_output(["id", "-un"], text=True), unit)
        self.assertIn("tools/vp/vp/autosave.py", unit)
        self.assertTrue((home / "tools/vp/vp/autosave.py").is_file())
        self.assertIn(
            "systemctl enable --now --quiet vp-autosave.service",
            (home / "sudo.log").read_text(),
        )

    def test_no_autosave_without_recovery_destination(self):
        git(self.repo, "rm", "-q", "viper.toml")
        git(self.repo, "commit", "-qm", "No recovery destination")
        source = worker.prepare(self.repo, None, self.root)
        home, result = self._install(source)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertFalse((home / "vp-autosave.service").exists())
        self.assertNotIn("Automatic saves", result.stdout)

    def test_shell_rejects_revision_mismatch_before_setup(self):
        source = worker.prepare(self.repo, None, self.root)
        worker.ensure_source_bundle(source)
        home, result = self._install(replace(source, revision="0" * 40))
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("differs", result.stderr)
        self.assertFalse((home / "tools/vp/launch-revision").exists())

    def test_bare_worker_has_the_same_nested_context(self):
        home, result = self._install(None)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual((home / "tools/vp/launch-project").read_text(), "\n")
        self.assertFalse((home / "projects").exists())
        self.assertFalse((home / "vp-autosave.service").exists())
        page = subprocess.check_output(
            [home / ".local/bin/vp", "help", "restore"],
            cwd=home,
            env=dict(os.environ, HOME=str(home)),
            text=True,
        )
        self.assertIn("vp restore list", page)

    def test_bare_worker_picks_up_later_checkout(self):
        (self.root / "launch-project").write_text("")
        (self.root / "launch-revision").unlink()
        (self.root / "launch-branch").unlink()
        (self.root / "launch-bucket").write_text("original-bucket")
        self._recovery_client()
        (self.repo / "file").write_text("work")
        self.assertIn(
            "1 tracked change", preempt.save_here(automatic=True, dry_run=True)
        )
        (self.repo.parent / "another/.git").mkdir(parents=True)
        with self.assertRaisesRegex(RuntimeError, "single project"):
            preempt.save_here(automatic=True)

    def test_private_launch_preserves_committed_bucket(self):
        from dataclasses import replace

        source = worker.prepare(self.repo, "main", self.root)
        home, result = self._install(replace(source, bucket="private-bucket"))
        self.assertEqual(result.returncode, 0, result.stderr)
        repo = home / "projects/demo"
        self.assertIn("private-bucket", (repo / "viper.toml").read_text())
        self.assertIn("original-bucket", self.config.read_text())
        git(repo, "add", "viper.toml")
        self.assertIn("original-bucket", git(repo, "show", ":viper.toml"))
        self.assertEqual(git(repo, "status", "--porcelain"), "")
        with (
            patch.object(preempt, "ROOT", home / "tools/vp"),
            patch.object(Path, "home", return_value=home),
            patch.object(preempt, "backup", return_value="saved") as backup,
        ):
            self.assertEqual(preempt.save_here(), "saved")
            self.assertEqual(backup.call_args.args[2], "private-bucket")
            self.assertEqual(recovery.state(repo)[2:], (b"", b""))

    def test_preemption_and_manual_save_target_the_launch_commit(self):
        self.config.write_text('[viper_cloud]\nprovider="gcs"\nbucket="changed-bucket"')
        git(self.repo, "commit", "-qam", "changed")
        git(self.repo, "replace", self.revision, "HEAD")
        with patch.object(preempt, "backup", return_value="saved") as backup:
            self.assertEqual(preempt.save_here(), "saved")
            with redirect_stdout(io.StringIO()):
                preempt.rescue("demo")
            self.assertEqual(backup.call_count, 2)
            for call in backup.call_args_list:
                self.assertEqual(
                    call.args, (self.repo, self.revision, "original-bucket")
                )

    def test_absent_destination_allows_only_clean_unchanged_checkout(self):
        git(self.repo, "rm", "-q", "viper.toml")
        git(self.repo, "commit", "-qm", "local")
        revision = git(self.repo, "rev-parse", "HEAD")
        (self.root / "launch-revision").write_text(revision)
        self.assertEqual(preempt.save_here(), "skipped · clean checkout")
        (self.repo / "local").touch()
        with self.assertRaisesRegex(ValueError, "--discard"):
            preempt.save_here()
        (self.repo / "local").unlink()
        (self.repo / ".viper").mkdir()
        with self.assertRaisesRegex(ValueError, "--discard"):
            preempt.save_here()

    def test_snapshot_collects_tracked_changes_and_valid_pointers_only(self):
        (self.repo / "file").write_text("edited\n")
        (self.repo / "private").touch()
        pointers = self.repo / ".viper/pointers/versions"
        pointers.mkdir(parents=True)
        good = "a" * 64 + ".sha256"
        (pointers / good).write_text("b" * 64 + "\n")
        (pointers / ("c" * 64 + ".sha256")).symlink_to(pointers / good)
        (pointers / ("d" * 64 + ".sha256")).write_text("invalid")
        archive, _ = recovery.snapshot(self.repo, self.revision, self.root)
        with tarfile.open(archive) as data:
            self.assertEqual(
                set(data.getnames()),
                {
                    "revision.json",
                    "tracked.patch",
                    f".viper/pointers/versions/{good}",
                },
            )
            self.assertIn(b"+edited", data.extractfile("tracked.patch").read())

    def test_new_publication_during_backup_invalidates_save(self):
        def backup(*args, **kwargs):
            op = self.repo / ".viper/publications/new/operation.json"
            op.parent.mkdir(parents=True)
            op.write_text("{}")
            return "saved"

        with (
            patch.object(preempt, "backup", side_effect=backup),
            patch.object(preempt, "publications", return_value=""),
            self.assertRaisesRegex(RuntimeError, "changed during save"),
        ):
            preempt.save_project("demo")

    def test_backup_checks_identity_and_upload_integrity(self):
        client = self._recovery_client()
        original = subprocess.run
        uploads = []
        checksum = {}

        def dispatch(args, **kwargs):
            if args[0] == "git":
                return original(args, **kwargs)
            uploads.append(args)
            checksum["md5Hash"] = base64.b64encode(
                hashlib.md5(args[-2].read_bytes(), usedforsecurity=False).digest()
            ).decode()
            return subprocess.CompletedProcess(args, 0)

        client.call.return_value = checksum
        self.enterContext(patch.object(preempt.subprocess, "run", side_effect=dispatch))
        self.assertIn("preview · 0 tracked", preempt.save_here(dry_run=True))
        self.assertEqual(uploads, [])
        message = preempt.save_here()
        self.assertEqual(len(uploads), 1)
        key = uploads[0][-1].removeprefix("gs://original-bucket/")
        self.assertTrue(
            key.startswith(f"vp/recovery/{'a' * 32}/{'b' * 32}/{self.revision}/")
        )
        self.assertIn(restore.recovery_id(key), message)
        self.assertIn("gs://original-bucket", message)
        self.assertNotIn(key, message)
        self.assertIn("--project=demo-project", uploads[0])
        self.assertIn("--account=" + client.service_account, uploads[0])
        self.assertIn("--if-generation-match=0", uploads[0])
        client.account = "other@example.invalid"
        with self.assertRaisesRegex(RuntimeError, "attached service account"):
            preempt.save_here()
        self.assertEqual(len(uploads), 1)

    def test_autosave_switched_branch_and_spot_recovery(self):
        origin = "https://github.com/example/demo.git"
        client = self._recovery_client(restore.repository_id(origin, "demo", "main"))
        git(self.repo, "remote", "add", "origin", origin)
        source = self.repo / "file"
        source.write_text("stashed on main")
        git(self.repo, "stash", "push", "-q")
        git(self.repo, "switch", "-qc", "dev/metrics")
        source.write_text("pushed")
        git(self.repo, "commit", "-qam", "published")
        base = git(self.repo, "rev-parse", "HEAD")
        git(self.repo, "update-ref", "refs/remotes/origin/dev/metrics", base)
        source.write_text("unsaved")
        archive = self.root / "saved.tar.gz"
        real = subprocess.run
        walls, keys = [], []

        def dispatch(args, **kwargs):
            if args[0] == "git":
                return real(args, **kwargs)
            if args[0] == "wall":
                walls.append(args[1])
            else:
                self.assertEqual(args[:3], ["gcloud", "storage", "cp"])
                archive.write_bytes(args[-2].read_bytes())
                keys.append(args[-1].removeprefix("gs://original-bucket/"))
                client.call.return_value = {
                    "md5Hash": base64.b64encode(
                        hashlib.md5(
                            archive.read_bytes(), usedforsecurity=False
                        ).digest()
                    ).decode()
                }
            return subprocess.CompletedProcess(args, 0)

        with (
            patch.object(preempt.subprocess, "run", side_effect=dispatch),
            patch("vp.git_sync.publish"),
            redirect_stdout(io.StringIO()) as journal,
        ):
            preempt.save_here(automatic=True, instance_id="42")
            self.assertEqual(walls, [])
            self.assertIn(
                "unchanged", preempt.save_here(automatic=True, instance_id="42")
            )
            self.assertEqual(len(keys), 1)
            preempt.rescue("demo")
            self.assertEqual(len(keys), 1)
            source.write_text("more changes")
            (self.root / "watch-saves").touch()
            preempt.save_here(automatic=True, instance_id="42")
            source.write_text("unsaved")
            client.call.side_effect = lambda *a, **kw: {}
            preempt.rescue("demo")
        self.assertEqual(len(walls), 3)
        for key, wall in zip(keys[:2], walls[:2], strict=True):
            self.assertTrue(
                key.startswith(
                    restore.prefix(
                        "a" * 32,
                        restore.repository_id(origin, "demo", "dev/metrics"),
                        base,
                    )
                )
            )
            self.assertIn("Save ID: " + restore.recovery_id(key), wall)
            self.assertIn(wall, journal.getvalue())
        self.assertIn("failed", walls[-1])
        self.assertNotIn(restore.recovery_id(keys[-1]), journal.getvalue())
        with self.assertRaisesRegex(ValueError, "stashes"):
            preempt.save_here()
        git(self.repo, "reset", "--hard", base)
        recovery.apply(self.repo, archive, base, dry_run=False)
        self.assertEqual(source.read_text(), "unsaved")

    def test_upload_reports_only_known_permission_denials(self):
        client = self._recovery_client()
        original = subprocess.run

        def dispatch(args, **kwargs):
            if args[0] == "git":
                return original(args, **kwargs)
            self.assertEqual(args[:3], ["gcloud", "storage", "cp"])
            return subprocess.CompletedProcess(
                args, 1, stderr=b"secret\xff\n" + detail.encode()
            )

        self.enterContext(patch.object(preempt.subprocess, "run", side_effect=dispatch))
        for detail, permission in (
            ("does not have storage.objects.list access", "storage.objects.list"),
            ("Permission 'storage.objects.create' denied", "storage.objects.create"),
            ("Permission 'storage.objects.get' denied", "storage.objects.get"),
            ("Permission 'storage.objects.delete' denied", None),
            ("storage.objects.list succeeded, then network failed", None),
        ):
            with self.subTest(detail=detail):
                with self.assertRaises(RuntimeError) as error:
                    preempt.save_here()
                message = str(error.exception)
                self.assertNotIn("secret", message)
                self.assertIn("gs://original-bucket", message)
                if permission:
                    self.assertIn(
                        f"grant {permission} to {client.service_account}", message
                    )
                else:
                    self.assertNotIn("storage.objects.", message)
                    self.assertIn("vp doctor viper", message)


class Workers(unittest.TestCase):
    def test_spot_notice_is_independent_of_machine_and_project(self):
        for kind, model in (
            ("cpu", "SPOT"),
            ("gpu", "SPOT"),
            ("cpu", "STANDARD"),
            ("gpu", "FLEX_START"),
        ):
            req = capacity_advisor.Request(kind, model, 3600)
            body = leases.insert_body(
                req,
                "vm",
                "lease",
                "zone",
                "subnet",
                service_account="worker@example.invalid",
                owner="f" * 32,
            )
            self.assertEqual(
                body["scheduling"].get("preemptionNoticeDuration"),
                {"seconds": "120"} if model == "SPOT" else None,
            )
        with patch.object(
            preempt, "metadata", side_effect=[("FALSE", "a"), ("TRUE", "b")]
        ) as read:
            preempt.wait()
            self.assertIn("last_etag=a", read.call_args.args[0])

    def test_cpu_fallback_and_gpu_image_boundaries(self):
        cloud = Mock(project="demo-project")
        source = worker.Source("demo", "main", "a" * 40, "", Path("source.bundle"), {})
        self.assertEqual(
            worker.select_image(cloud, "gpu", "auto", source), (None, "", None)
        )
        image, rev, details = worker.select_image(cloud, "cpu", "auto", source)
        self.assertEqual((image, rev, details["match"]), (None, "", "fallback"))
        self.assertEqual(details["revision"], source.revision)
        for kind, choice in (
            ("cpu", "cuda"),
            ("gpu", "demo"),
            ("gpu", "ubuntu"),
            ("cpu", "demo"),
        ):
            with self.assertRaises(ValueError):
                worker.select_image(cloud, kind, choice, source)
        cloud.call.assert_not_called()

    def test_plan_status_and_image_without_admission(self):
        row = {
            "zone": "us-east4-a",
            "source": "standard",
            "obtainability": None,
            "estimated_spot_seconds": None,
            "network": {"create": False},
        }
        for kind, ranked, as_json in (("cpu", [row], False), ("gpu", [], True)):
            report = {
                "machine": "demo",
                "model": "STANDARD",
                "project": "demo-project",
                "seconds": 3600,
                "ranked": ranked,
                "excluded": {"us-west1": "quota"},
            }
            args = SimpleNamespace(
                kind=kind,
                model="STANDARD",
                duration=3600,
                region=None,
                nat="existing",
                machine=None,
                project=None,
                image="auto",
                tunnel=None,
                plan=True,
                json=as_json,
            )
            with (
                patch("vp.pricing.placement", return_value=report),
                patch.object(leases, "admit", side_effect=AssertionError),
                patch.object(worker, "package", side_effect=AssertionError),
                redirect_stdout(io.StringIO()) as output,
            ):
                launch = runpy.run_path(str(worker.ROOT / "vp/cli.py"))["launch"]
                if ranked:
                    launch(args, Mock(), None)
                    self.assertIn("us-east4-a", output.getvalue())
                    self.assertIn("quota", output.getvalue())
                else:
                    with self.assertRaises(SystemExit) as error:
                        launch(args, Mock(), None)
                    self.assertEqual(error.exception.code, 1)
                    self.assertEqual(
                        json.loads(output.getvalue())["image"], leases.IMAGES[kind]
                    )

    def test_bare_worker_and_remote_identity(self):
        with (
            tempfile.TemporaryDirectory() as tmp,
            patch.object(preempt, "ROOT", Path(tmp)),
            patch.object(Path, "home", return_value=Path(tmp)),
            patch.object(preempt, "metadata", return_value=("11", None)),
        ):
            (Path(tmp) / "launch-project").write_text("\n")
            self.assertEqual(
                preempt.save_here(instance_id="11"), "skipped · no project"
            )
            with self.assertRaisesRegex(RuntimeError, "identity changed"):
                preempt.save_here(instance_id="12")
