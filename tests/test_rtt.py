"""Checkout schedules one independent, instance-pinned SSH measurement."""

import subprocess
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

from vp import cli, ssh_config, worker


class CheckoutRTT(unittest.TestCase):
    def setUp(self):
        self.cloud = Mock(project="example-project", account="user@example.org")
        self.lease = {"name": "vp-cpu-1-2", "zone": "us-east4-c", "id": "123"}
        source = worker.Source("repo", "main", "abc", "", Path("source"), {})
        self.enterContext(patch.object(worker, "prepare", return_value=source))
        self.enterContext(
            patch.object(worker, "select_image", return_value=(None, None))
        )
        self.enterContext(patch.object(cli.cache_launch, "configured"))
        self.enterContext(patch.object(cli.cache_launch, "Launch"))
        self.enterContext(patch.object(cli.runtime, "plan", return_value={"layers": {}}))
        self.enterContext(patch("vp.cache_launch.configured"))
        self.enterContext(patch("vp.runtime.plan", return_value={"layers": {}, "image_id": "42"}))
        self.enterContext(patch("vp.cache_launch.Launch"))
        self.enterContext(patch.object(worker, "package"))
        self.enterContext(
            patch.object(
                cli, "placement", return_value={"ranked": [{"source": "standard", "zone": self.lease["zone"]}]}
            )
        )
        self.enterContext(patch.object(cli.buckets, "select", return_value="example"))
        self.enterContext(patch.object(cli.buckets, "default", return_value="default"))
        self.enterContext(patch.object(cli, "admit", return_value=self.lease))
        self.enterContext(patch.object(cli, "release"))
        self.enterContext(patch.object(cli.lifecycle, "connection"))
        self.enterContext(patch.object(cli.lifecycle, "connect"))
        self.enterContext(patch.object(cli.peers, "try_pair"))
        self.install = self.enterContext(
            patch.object(worker, "install", return_value=[])
        )
        self.emit = self.enterContext(patch.object(cli.receipt, "emit"))
        self.spawn = self.enterContext(patch.object(subprocess, "Popen"))

    def launch(self, kind):
        self.lease["name"] = f"vp-{kind}-1-2"
        _, args = cli.parse_cli([kind, "--project", ".", "--nat", "private", "--json"])
        cli.launch(args, self.cloud, Path("."))

    def test_both_launches_detach_without_waiting(self):
        for kind in ("cpu", "gpu"):
            with self.subTest(kind=kind):
                self.spawn.reset_mock()
                self.launch(kind)
                self.spawn.assert_called_once()
                (command,) = self.spawn.call_args.args
                self.assertEqual(
                    command[1:],
                    [
                        "-m",
                        "vp.ssh_config",
                        self.lease["name"],
                        "123",
                        "us-east4-c",
                        self.cloud.project,
                        self.cloud.account,
                    ],
                )
                options = self.spawn.call_args.kwargs
                self.assertTrue(options["start_new_session"])
                for stream in ("stdin", "stdout", "stderr"):
                    self.assertEqual(options[stream], subprocess.DEVNULL)
                self.assertFalse(self.spawn.return_value.mock_calls)

    def test_rollback_never_samples(self):
        for operation in (self.install, self.emit):
            operation.side_effect = RuntimeError("failed")
            with self.assertRaisesRegex(RuntimeError, "failed"):
                self.launch("gpu")
            operation.side_effect = None
        self.spawn.assert_not_called()

    def test_spawn_failure_preserves_checkout(self):
        self.spawn.side_effect = OSError("unavailable")
        self.launch("cpu")
        self.emit.assert_called_once()
        cli.lifecycle.connect.assert_called_once()

    def test_private_route_uses_verified_instance_and_no_agent(self):
        def inspect(command, vm, short, zone):
            config = Path(command[command.index("-F") + 1]).read_text()
            self.assertIn("HostKeyAlias compute.123", config)
            self.assertIn("StrictHostKeyChecking yes", config)
            self.assertIn("ForwardAgent no", config)
            self.assertIn(f"start-iap-tunnel {vm} %p", config)
            self.assertIn(f"--zone={zone}", config)
            self.assertIn("-a", command)

        with (
            patch("shutil.which", return_value="/bin/gcloud"),
            patch.object(subprocess, "run", return_value=Mock(returncode=0)),
            patch.object(ssh_config, "_measure", side_effect=inspect) as measure,
        ):
            ssh_config._capture(
                "vp-gpu-1-2",
                "123",
                "us-east4-c",
                self.cloud.project,
                self.cloud.account,
            )
            measure.assert_called_once()
