"""Exercise the public release guarantees without a cloud account."""

import io
import json
import os
import runpy
import subprocess
import sys
import tarfile
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest.mock import Mock, call, patch

from vp import __version__, cloud, config, network, onboarding, preempt, worker

CLI = Path(__file__).resolve().parents[1] / "vp/cli.py"


class Acceptance(unittest.TestCase):
    """Verify both sides of each release requirement on an isolated workstation."""

    def setUp(self):
        """Keep credentials, Git configuration and project files local to the test."""
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.repo = self.root / "projects" / "demo"
        self.repo.mkdir(parents=True)
        self.enterContext(patch.object(sys, "path", sys.path.copy()))
        self.enterContext(
            patch.dict(
                os.environ,
                {
                    "HOME": str(self.root),
                    "GIT_CONFIG_NOSYSTEM": "1",
                    "GIT_CONFIG_GLOBAL": str(self.root / "gitconfig"),
                    "GIT_ALLOW_PROTOCOL": "file",
                    "GIT_TERMINAL_PROMPT": "0",
                },
            )
        )
        self.enterContext(
            patch("urllib.request.urlopen", side_effect=AssertionError("live request"))
        )

    def test_extraction(self):
        """The worker payload delivers the same self-contained CLI as the workstation."""
        with tarfile.open(worker.package(self.root)) as archive:
            archive.extractall(self.root / "worker", filter="data")
        executable = self.root / "worker/vp/cli.py"

        def invoke(*args):
            return subprocess.check_output(
                [sys.executable, "-IB", executable, *args],
                cwd=self.root,
                env={"HOME": str(self.root), "PATH": ""},
                text=True,
            )

        self.assertEqual(invoke("--version"), f"vp {__version__}\n")
        self.assertIn("--plan", invoke("help", "save"))
        self.assertIn("--json", invoke("help", "status"))
        page = invoke("help")
        for name in (
            "init",
            "doctor",
            "spot",
            "time",
            "cpu",
            "gpu",
            "status",
            "cost",
            "ssh",
            "save",
            "restore",
            "stop",
            "start",
            "release",
            "image",
            "nat",
        ):
            self.assertRegex(page, rf"(?m)^  {name}\s")

    def test_exclude_unrelated_modules(self):
        """A nested launch must only ship the declared vp runtime."""
        installed = self.root / "site-packages"
        with tarfile.open(worker.package(self.root)) as archive:
            archive.extractall(installed, filter="data")
        private = installed / "unrelated.py"
        private.write_text("unrelated")
        (installed / "vp/other.py").write_text("unrelated")
        with patch.object(worker, "ROOT", installed):
            with tarfile.open(worker.package(self.root)) as archive:
                self.assertEqual(archive.getnames(), worker.tools())
                self.assertNotIn("unrelated.py", archive.getnames())
                self.assertNotIn("vp/other.py", archive.getnames())
                self.assertNotIn("README.md", archive.getnames())
            # A declared path cannot redirect the archive to another package.
            resource = installed / "vp/cloud.py"
            resource.unlink()
            resource.symlink_to(private)
            with self.assertRaisesRegex(ValueError, "unsafe worker resource"):
                worker.package(self.root)

    def test_reject_private(self):
        """Reject private launch flags and embedded credentials before authentication."""
        parse = runpy.run_path(str(CLI))["parse_cli"]
        with patch.object(
            subprocess, "Popen", side_effect=AssertionError("external command")
        ):
            common = {
                "kind",
                "project_arg",
                "image_arg",
                "project",
                "image",
                "branch",
                "tunnel",
                "scp",
                "run",
                "handoff",
                "no_tunnel",
                "bare",
                "restore",
                "json",
                "gcp_project",
                "verbose",
                "nat",
                "refresh",
                "region",
                "zone",
                "duration",
                "model",
                "plan",
            }
            for kind, extra in (("cpu", {"machine"}), ("gpu", {"gpu", "count", "machine", "flex_wait", "no_handoff"})):
                _, args = parse([kind])
                self.assertEqual(set(vars(args)), common | extra)
            for flag in ("--private-tools", "--ssh-only"):
                with (
                    self.subTest(flag=flag),
                    redirect_stderr(io.StringIO()) as error,
                    self.assertRaises(SystemExit) as stop,
                ):
                    parse(["cpu", flag])
                self.assertEqual(stop.exception.code, 2)
                self.assertIn(flag, error.getvalue())
            with self.assertRaisesRegex(ValueError, "credentials"):
                worker.checkout("https://token@example.invalid/lab/project.git")

    def test_resolution(self):
        """Carry precedence through authentication and project-scoped requests."""
        user = self.root / ".config/vp/config.toml"
        user.parent.mkdir(parents=True)
        user.write_text(
            '[gcp]\nproject = "user-project"\naccount = "operator@example.org"\n'
        )
        (self.repo / "vp.toml").write_text('[gcp]\nproject = "repo-project"\n')
        with patch.object(
            subprocess, "check_output", return_value="test-token"
        ) as command:
            self.assertEqual(config.resolve().project, "user-project")
            self.assertEqual(
                config.resolve(repository=self.repo).project, "repo-project"
            )
            settings = config.resolve(repository=self.repo, gcp_project="cli-project")
            self.assertEqual(
                settings,
                config.resolve(repository=self.repo, gcp_project="cli-project"),
            )
            client = cloud.Cloud(settings)
        command.assert_called_once()
        self.assertIn("--account=operator@example.org", command.call_args.args[0])
        self.assertIn("--project=cli-project", command.call_args.args[0])
        self.assertTrue(client.compute.endswith("/projects/cli-project"))
        self.assertEqual(
            client.service_account,
            "vp-worker@cli-project.iam.gserviceaccount.com",
        )

    def test_reject_ambiguous(self):
        """Incomplete cloud identities and ambiguous local names fail before launch."""
        with patch.object(
            subprocess, "Popen", side_effect=AssertionError("external command")
        ):
            for settings in (
                config.Settings(project="example-lab"),
                config.Settings(account="me@example.org"),
            ):
                with (
                    self.subTest(settings=settings),
                    self.assertRaisesRegex(ValueError, "project and account"),
                ):
                    cloud.Cloud(settings)
            with self.assertRaisesRegex(ValueError, "selected project"):
                config.Settings(
                    project="example-lab",
                    account="me@example.org",
                    service_account="worker@other-project.iam.gserviceaccount.com",
                )
            (self.repo / ".git").mkdir()
            (self.root / "Developer/demo/.git").mkdir(parents=True)
            with self.assertRaisesRegex(ValueError, "Several checkouts"):
                worker.checkout("demo")

    def test_onboarding(self):
        """Plan, initialize and recheck a project without mutating cloud resources."""
        cli = runpy.run_path(str(CLI))
        target = self.root / ".config/vp/config.toml"

        def invoke(*words, expected=0):
            """Pass the actual options through the public parser and dispatch."""
            parser, args = cli["parse_cli"]([*words, "--json"])
            with redirect_stdout(io.StringIO()) as output:
                code = cli["dispatch"](parser, args)
            result = json.loads(output.getvalue())
            self.assertEqual(code, expected, result)
            self.assertEqual(result["ok"], expected == 0)
            return result["checks"]

        with (
            patch.object(onboarding, "repository", return_value=None),
            patch.object(
                config, "_context", return_value={"account": "operator@example.org"}
            ),
            patch.object(cloud.Cloud, "refresh"),
            patch.object(
                onboarding.gcp_setup, "initialize", return_value=[]
            ) as inspect,
            patch.object(network, "bindings", return_value=[]) as policy,
            patch.object(onboarding.iap, "ready", return_value=True),
            patch.object(network, "ready", return_value=True),
            patch.object(network, "egress", return_value={"create": True}),
            patch.object(
                subprocess, "Popen", side_effect=AssertionError("external command")
            ),
        ):
            findings = invoke("doctor", "gcp", expected=1)
            self.assertTrue(any("--gcp" in row["fix"] for row in findings))
            init = ("init", "--batch", "--gcp", "example-lab")
            invoke(*init, "--plan")
            self.assertFalse(target.exists())
            invoke(*init)
            self.assertEqual(config.resolve().project, "example-lab")
            saved = target.stat()
            invoke(*init)
            findings = invoke("doctor")
            policy.assert_called_once()
            self.assertTrue(
                any(
                    row["name"] == "VM access" and row["detail"].startswith("Worker ·")
                    for row in findings
                )
            )
            self.assertTrue(any("example-lab" in row["detail"] for row in findings))
            self.assertEqual(target.stat().st_mtime_ns, saved.st_mtime_ns)
            self.assertEqual(inspect.call_count, 4)
            for request in inspect.call_args_list:
                self.assertFalse(request.kwargs["apply"])

    def test_reject_unsafe(self):
        """An existing-only network policy stops at inspection if the gateway is absent."""
        client = Mock()
        subnet = "/regions/us-east4/subnetworks/default"
        client.call.side_effect = [
            {"network": "projects/lab/global/networks/default", "selfLink": subnet},
            {},
        ]
        with self.assertRaisesRegex(ValueError, "No existing Cloud NAT"):
            network.ensure(client, "us-east4", "existing")
        self.assertEqual(
            client.mock_calls,
            [call.call(subnet), call.call("/regions/us-east4/routers")],
        )

    def git(self, *args, cwd=None):
        """Run Git in a local fixture restricted to the file transport."""
        return subprocess.check_output(
            ["git", "-C", cwd or self.repo, *args], text=True
        ).strip()

    def commit_project(self):
        """Create the launch commit and its artifact destination."""
        self.git("init", "-q", "-b", "main")
        self.git("config", "user.name", "Demo")
        self.git("config", "user.email", "demo@example.invalid")
        (self.repo / "viper.toml").write_text(
            '[viper_cloud]\nprovider="gcs"\nbucket="demo-artifacts"\n'
        )
        (self.repo / "train.py").write_text("version = 1\n")
        self.git("add", ".")
        self.git("commit", "-qm", "Launch")
        return self.git("rev-parse", "HEAD")

    def test_reconstruction(self):
        """A later commit cannot change the branch contents frozen into a launch."""
        revision = self.commit_project()
        source = worker.prepare(self.repo, "main", self.root)
        (self.repo / "train.py").write_text("version = 2\n")
        self.git("commit", "-qam", "Newer revision")
        checkout = self.root / "copy"
        self.git("clone", "-q", "-b", source.branch, worker.ensure_source_bundle(source), checkout)
        self.assertEqual(source.revision, revision)
        self.assertEqual(self.git("rev-parse", "HEAD", cwd=checkout), revision)
        self.assertEqual((checkout / "train.py").read_text(), "version = 1\n")
        self.assertEqual(source.bucket, "demo-artifacts")

    def test_reject_unpinned(self):
        """Recovery ignores staged redirects and refuses a mutable revision marker."""
        revision = self.commit_project()
        (self.repo / "viper.toml").write_text(
            '[viper_cloud]\nprovider="gcs"\nbucket="wrong-artifacts"\n'
        )
        self.git("add", "viper.toml")
        source = worker.prepare(self.repo, "main", self.root)
        self.assertTrue(source.dirty)
        self.assertEqual(source.bucket, "demo-artifacts")
        (self.root / "launch-project").write_text("demo")
        marker = self.root / "launch-revision"
        with (
            patch.object(preempt, "ROOT", self.root),
            patch.object(preempt, "backup", return_value="preview") as backup,
            patch.object(preempt, "publications", return_value=""),
        ):
            marker.write_text(revision)
            preempt.save_project("demo", dry_run=True)
            marker.write_text("HEAD")
            with self.assertRaisesRegex(ValueError, "Invalid launch revision"):
                preempt.save_project("demo", dry_run=True)
            backup.assert_called_once()
            self.assertEqual(
                backup.call_args.args, (self.repo, revision, "demo-artifacts")
            )
            self.assertTrue(backup.call_args.kwargs["dry_run"])
            state, _ = backup.call_args.kwargs["captured"]
            self.assertEqual(state[:2], ("main", revision))
