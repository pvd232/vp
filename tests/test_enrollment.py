"""Exercise gateway enrollment across a simulated installer SSH boundary."""

import base64
import io
import json
import os
import socket
import subprocess
import sys
import tarfile
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest.mock import Mock, patch

from vp import cli, enrollment, worker

WIRE = b"\x00\x00\x00\x0bssh-ed25519\x00\x00\x00\x20" + bytes(range(32))
KEY = "ssh-ed25519 " + base64.b64encode(WIRE).decode()
GRANT = f"restrict {KEY} vp-gateway\n".encode()


class Launcher(unittest.TestCase):
    def setUp(self):
        self.home = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.enterContext(patch.object(Path, "home", return_value=self.home))
        self.enterContext(patch("socket.gethostname", return_value="laptop"))
        self.path = self.home / ".config/vp/gateway.json"
        self.path.parent.mkdir(parents=True)
        self.scope = {"project": "demo-project", "account": "user@example.org"}
        self.path.with_name("config.toml").write_text(
            '[gcp]\nproject="demo-project"\naccount="user@example.org"\n'
        )
        self.configure(public_key=KEY + " ignored $(comment)")
        self.lease = {"project": "demo-project", "zone": "us-east4-a", "id": "123"}
        self.ssh = ["installer", "--tunnel-through-iap"]
        self.flags = ["--", "-a", "-T", "-o", "ControlPath=installer"]
        self.err = self.enterContext(redirect_stderr(io.StringIO()))
        self.run = self.enterContext(patch("subprocess.run"))

        def cloud(settings, *, forecast=False):
            return Mock(
                project=settings.project,
                account=settings.account,
                service_account=settings.service_account,
                settings=settings,
            )

        self.enterContext(patch("vp.cli.Cloud", side_effect=cloud))
        self.enterContext(patch("vp.cli.admit", return_value=self.lease))
        self.release = self.enterContext(patch("vp.cli.release"))
        self.enterContext(
            patch("vp.cli.placement", return_value={"ranked": [{"source": "standard", "zone": self.lease["zone"]}]})
        )
        self.enterContext(
            patch("vp.worker.select_image", return_value=(None, None))
        )
        self.enterContext(
            patch(
                "vp.lifecycle.connection",
                return_value=(self.lease, self.ssh, self.flags),
            )
        )
        self.install = self.enterContext(patch("vp.worker.install", return_value=[]))
        for target in (
            "worker.package",
            "buckets.ensure",
            "ssh_config.schedule_rtt",
            "lifecycle.connect",
            "peers.try_pair",
        ):
            self.enterContext(patch("vp." + target))

    def configure(self, **changes):
        self.path.write_text(json.dumps({**self.scope, "public_key": KEY, **changes}))

    def launch(self, kind="cpu", *options):
        self.lease["name"] = f"vp-{kind}-1-2"
        with redirect_stdout(io.StringIO()) as out:
            cli.dispatch(*cli.parse_cli([kind, "--json", *(options or ["--bare"])]))
        self.assertNotIn(KEY, out.getvalue())
        return json.loads(out.getvalue())

    def test_only_public_key_on_installer_stdin_for_both_kinds(self):
        for role, options in (("cpu", []), ("gpu", ["--bare", "--ssh"])):
            with self.subTest(role=role):
                self.run.reset_mock()
                receipt = self.launch(role, *options)
                self.run.assert_called_once()
                argv = self.run.call_args.args[0]
                command = (
                    '--command=/usr/bin/python3 -I "$HOME/tools/vp/vp/enrollment.py" '
                )
                self.assertEqual(
                    argv, [*self.ssh, command + receipt["name"], *self.flags]
                )
                self.assertEqual(self.run.call_args.kwargs["input"], KEY.encode())
                self.assertNotIn(KEY, str(self.install.call_args))
                self.assertNotIn(KEY, self.err.getvalue())

    def test_absent_or_different_scope_is_silent(self):
        self.path.unlink()
        self.launch()
        for changes in ({"project": "other-project"}, {"account": "User@example.org"}):
            self.configure(**changes)
            self.launch()
        self.run.assert_not_called()
        self.assertEqual(self.err.getvalue(), "")

    def test_checkout_cannot_supply_the_key_or_select_its_scope(self):
        repo = self.home / "checkout"
        (repo / ".git").mkdir(parents=True)
        source = worker.Source("demo", "main", "abc", "", repo / "bundle", {})
        self.path.rename(repo / "gateway.json")
        with (
            patch("vp.worker.checkout", return_value=repo),
            patch("vp.worker.prepare", return_value=source),
            patch("vp.cache_launch.configured"),
            patch("vp.runtime.plan", return_value={"layers": {}, "image_id": "42"}),
            patch("vp.cache_launch.Launch"),
        ):
            self.launch("cpu", str(repo))
            self.path.symlink_to(repo / "gateway.json")
            self.launch("cpu", str(repo))
            self.path.unlink()
            self.configure(project="other-project")
            (repo / "vp.toml").write_text('[gcp]\nproject="other-project"\n')
            self.launch("cpu", str(repo))
            self.run.assert_not_called()
            self.configure()
            (repo / "vp.toml").unlink()
            self.launch("cpu", str(repo))
            self.run.assert_called_once()

    def test_invalid_config_never_reaches_ssh_or_the_receipt(self):
        for key in (
            [KEY],
            "ssh-rsa AAAA",
            "command=bad " + KEY,
            KEY + "\n" + KEY,
            KEY + "\rcomment",
            KEY[:-1],
            "ssh-ed25519 " + "A" * 68,
        ):
            self.configure(public_key=key)
            self.launch()
        for invalid in (
            "{",
            "[]",
            '{"account":"duplicate",' + self.path.read_text()[1:],
        ):
            self.path.write_text(invalid)
            self.launch()
        self.configure(extra="unexpected")
        self.launch()
        self.configure()
        self.path.chmod(0o666)
        self.launch()
        self.run.assert_not_called()
        self.release.assert_not_called()
        self.assertNotIn(KEY, self.err.getvalue())

    def test_plans_tunnels_and_nested_launches_do_not_read_settings(self):
        with patch.object(enrollment, "_configured_key") as read:
            self.launch("cpu", "--bare", "--plan")
            with (
                patch("vp.gcp_setup.check_tunnel_secret"),
                patch("vp.worker.prepare_tunnel"),
                patch("vp.worker.check_tunnel"),
            ):
                self.launch("cpu", "--bare", "--tunnel", "demo")
            with patch("vp.lifecycle.local_name", return_value="vp-gpu-4-5"):
                self.launch()
            account = "vp-worker@demo-project.iam.gserviceaccount.com"
            self.path.with_name("config.toml").write_text(
                f'[gcp]\nproject="demo-project"\naccount="{account}"\n'
            )
            with (
                patch("vp.iap.verify"),
                patch("vp.buckets.default", return_value="demo"),
            ):
                self.launch()
            read.assert_not_called()
            self.run.assert_not_called()

    def test_interrupted_enrollment_keeps_receipted_worker(self):
        self.run.side_effect = KeyboardInterrupt
        with self.assertRaises(KeyboardInterrupt):
            self.launch()
        self.release.assert_not_called()

    def test_failed_setup_or_receipt_never_enrolls(self):
        for step in ("vp.worker.install", "vp.receipt.emit"):
            with patch(step, side_effect=RuntimeError), self.assertRaises(RuntimeError):
                self.launch()
        self.run.assert_not_called()
        self.assertEqual(self.release.call_count, 2)

    def test_enrollment_failure_preserves_launch_and_redacts_output(self):
        self.run.side_effect = subprocess.CalledProcessError(1, KEY)
        self.assertEqual(self.launch()["name"], self.lease["name"])
        self.release.assert_not_called()
        self.assertIn("gateway", self.err.getvalue())
        self.assertNotIn(KEY, self.err.getvalue())


class WorkerLogin(unittest.TestCase):
    def setUp(self):
        self.home = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.ssh = self.home / ".ssh"
        self.auth = self.ssh / "authorized_keys"
        self.name = socket.gethostname().split(".")[0]

    def test_installed_helper_preserves_existing_keys_and_is_idempotent(self):
        root = self.home / "tools/vp"
        with tarfile.open(worker.package(self.home)) as archive:
            archive.extractall(root, filter="data")
        script = root / "vp/enrollment.py"
        existing = b"# preserved \xff\nssh-ed25519 another-key"
        self.ssh.mkdir(mode=0o700)
        self.auth.write_bytes(existing)
        for _ in range(2):
            subprocess.run(
                [sys.executable, "-I", script, self.name],
                env={"HOME": str(self.home)},
                input=KEY.encode(),
                check=True,
            )
        self.assertEqual(self.auth.read_bytes(), existing + b"\n" + GRANT)

    def test_new_grant_is_private_and_refuses_wrong_host_or_another_key(self):
        with patch.object(Path, "home", return_value=self.home):
            with self.assertRaises(ValueError):
                enrollment._authorize(self.name + "-wrong", KEY)
            self.assertFalse(self.ssh.exists())
            enrollment._authorize(self.name, KEY)
            self.assertEqual(self.ssh.stat().st_mode & 0o777, 0o700)
            self.assertEqual(self.auth.stat().st_mode & 0o777, 0o600)
            with self.assertRaises(ValueError):
                enrollment._authorize(self.name, KEY[:-1] + "A")
            self.assertEqual(self.auth.read_bytes(), GRANT)

    def test_refuses_redirection_of_worker_ssh_files(self):
        other = self.home / "other"
        other.mkdir()
        target = other / "authorized_keys"
        target.write_bytes(b"preserved")
        with patch.object(Path, "home", return_value=self.home):
            self.ssh.symlink_to(other)
            with self.assertRaises(OSError):
                enrollment._authorize(self.name, KEY)
            self.ssh.unlink()
            self.ssh.mkdir()
            for link in (os.symlink, os.link):
                link(target, self.auth)
                with self.assertRaises((OSError, ValueError)):
                    enrollment._authorize(self.name, KEY)
                self.auth.unlink()
        self.assertEqual(target.read_bytes(), b"preserved")
