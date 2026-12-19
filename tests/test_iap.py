"""Verify administrator setup and the nested launch preflight offline."""

import io
import json
import runpy
import subprocess
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

from dgcloud import iap, network

CLI = Path(__file__).resolve().parents[1] / "dgcloud/cli.py"
PROJECT = "research-lab"
WORKER = f"training@{PROJECT}.iam.gserviceaccount.com"
GRANT = {
    "role": iap.ROLE,
    "members": ["serviceAccount:" + WORKER],
    "condition": {"expression": "destination.port == 22"},
}
RULE = {
    "direction": "INGRESS",
    "network": f"projects/{PROJECT}/global/networks/default",
    "sourceRanges": ["35.235.240.0/20"],
    "targetTags": ["allocate-ssh"],
    "allowed": [{"IPProtocol": "tcp", "ports": ["22"]}],
}


def host(account="operator@example.org"):
    return Mock(project=PROJECT, account=account, service_account=WORKER)


def policy(*bindings):
    return subprocess.CompletedProcess([], 0, stdout=json.dumps({"bindings": bindings}))


class WorkerAccess(unittest.TestCase):
    def test_only_missing_grants_are_added(self):
        cloud = host()
        cloud.call.return_value = RULE
        existing = [
            dict(GRANT, members=["serviceAccount:other"]),
            dict(GRANT, condition={"expression": "destination.port == 443"}),
        ]
        with patch.object(
            iap.subprocess,
            "run",
            side_effect=[policy(*existing), policy(GRANT), policy(GRANT)],
        ) as run:
            self.assertTrue(iap.setup(cloud))
            self.assertFalse(iap.setup(cloud))
        calls = [c.args[0] for c in run.call_args_list]
        self.assertEqual(
            [args[2] for args in calls],
            ["get-iam-policy", "add-iam-policy-binding", "get-iam-policy"],
        )
        add = calls[1]
        self.assertEqual(add[3], PROJECT)
        self.assertIn("--account=" + cloud.account, add)
        self.assertIn("--project=" + cloud.project, add)
        self.assertIn("--member=serviceAccount:" + WORKER, add)
        self.assertIn("--role=roles/iap.tunnelResourceAccessor", add)
        self.assertIn(
            "--condition=title=allocate-worker-ssh,expression=destination.port == 22",
            add,
        )

    def test_firewall_is_scoped_to_iap_and_tagged_vms(self):
        cloud = host()
        cloud.call.side_effect = [None, None, RULE]
        with patch.object(iap.subprocess, "run", return_value=policy(GRANT)) as run:
            self.assertFalse(iap.ready(cloud))
            self.assertEqual(run.call_count, 1)
            self.assertTrue(iap.setup(cloud))
            self.assertTrue(iap.ready(cloud))
        cloud.call.assert_called_with(
            "/global/firewalls/allocate-iap-ssh", missing=True
        )
        calls = [c.args[0] for c in run.call_args_list]
        self.assertEqual(
            [c[2] for c in calls],
            ["get-iam-policy", "get-iam-policy", "firewall-rules", "get-iam-policy"],
        )
        self.assertIn("--target-tags=allocate-ssh", calls[2])
        self.assertIn("--source-ranges=35.235.240.0/20", calls[2])
        self.assertIn("--allow=tcp:22", calls[2])
        self.assertIn("--network=default", calls[2])

    def test_conflicting_firewall_is_left_untouched(self):
        cloud = host()
        for changed in (
            {"disabled": True},
            {"sourceRanges": ["0.0.0.0/0"]},
            {"network": "projects/test/global/networks/other"},
            {"targetTags": []},
            {"direction": "EGRESS"},
            {"allowed": [{"IPProtocol": "tcp"}]},
        ):
            cloud.call.return_value = dict(RULE, **changed)
            with (
                self.subTest(changed=changed),
                patch.object(network, "bindings", side_effect=AssertionError),
                self.assertRaisesRegex(ValueError, "Conflicting firewall"),
            ):
                iap.setup(cloud)

    def test_rejects_cross_project_grants(self):
        cloud = host()
        cloud.service_account = "worker@unrelated.iam.gserviceaccount.com"
        with self.assertRaisesRegex(ValueError, "selected project"):
            iap.setup(cloud)
        cloud.call.assert_not_called()

    def test_worker_cannot_grant_itself_access(self):
        cloud = host(WORKER)
        with self.assertRaisesRegex(ValueError, "Workers cannot"):
            iap.setup(cloud)
        cloud.call.assert_not_called()

    def test_denied_iam_stops_before_creating_firewall(self):
        cloud = host()
        cloud.call.return_value = None
        failed = subprocess.CompletedProcess(
            [], 1, stderr="ERROR: Project access denied."
        )
        with (
            patch.object(iap.subprocess, "run", return_value=failed) as run,
            self.assertRaisesRegex(RuntimeError, "vp init --admin"),
        ):
            iap.setup(cloud)
        run.assert_called_once()
        self.assertEqual(run.call_args.args[0][2], "get-iam-policy")

    def test_only_ssh_greeting_proves_access(self):
        for greeting in (b"SSH-2.0-OpenSSH_9.6\r\n", b""):
            with (
                patch(
                    "dgcloud.preempt.metadata",
                    side_effect=[("cpu", None), ("zones/us-east4-a", None)],
                ),
                patch.object(iap.subprocess, "Popen") as popen,
                patch.object(iap.select, "select", return_value=([1], [], [])),
                patch.object(iap.os, "read", return_value=greeting),
            ):
                proc = popen.return_value.__enter__.return_value
                proc.returncode = 0
                worker = host(WORKER)
                if greeting:
                    iap.verify(worker)
                else:
                    with self.assertRaisesRegex(RuntimeError, "No SSH greeting"):
                        iap.verify(worker)
                cmd = popen.call_args.args[0]
                self.assertEqual(cmd[2:5], ["start-iap-tunnel", "cpu", "22"])
                self.assertIn("--zone=us-east4-a", cmd)
                self.assertIn("--account=" + WORKER, cmd)
                self.assertIn("--project=" + PROJECT, cmd)
                proc.kill.assert_called_once()

    def test_nested_launch_denial_stops_before_any_allocation(self):
        launch = runpy.run_path(str(CLI))["launch"]
        with (
            patch.object(iap, "verify", side_effect=RuntimeError("denied")) as verify,
            patch.object(iap, "setup", side_effect=AssertionError),
            patch.dict(
                launch.__globals__,
                placement=Mock(side_effect=AssertionError),
                admit=Mock(side_effect=AssertionError),
            ),
            self.assertRaisesRegex(RuntimeError, "denied"),
        ):
            launch(SimpleNamespace(plan=False), host(WORKER), Path("."))
        verify.assert_called_once()

    def test_launch_and_plan_never_provision_iam(self):
        launch = runpy.run_path(str(CLI))["launch"]
        for kind, plan in (("cpu", False), ("cpu", True), ("gpu", False)):
            args = SimpleNamespace(
                kind=kind,
                plan=plan,
                json=True,
                model="STANDARD",
                duration=3600,
                region="us-west1",
                nat="ephemeral",
                project=None,
                image=None,
                tunnel=None,
                machine=None,
            )
            with (
                patch.object(iap, "verify", side_effect=AssertionError),
                patch.object(iap, "setup", side_effect=AssertionError),
                patch.object(network, "setup", side_effect=AssertionError),
                patch("dgcloud.worker.package"),
                patch("dgcloud.buckets.ensure") as ensure,
                patch("dgcloud.worker.select_image", return_value=(None, None, None)),
                patch.dict(
                    launch.__globals__,
                    placement=Mock(return_value={"ranked": [{"source": "standard"}]}),
                    setup_lease=Mock(side_effect=RuntimeError("admit")),
                ),
                redirect_stdout(io.StringIO()),
            ):
                if plan:
                    launch(args, host(), Path("."))
                else:
                    with self.assertRaisesRegex(RuntimeError, "admit"):
                        launch(args, host(), Path("."))
                self.assertEqual(ensure.call_count, int(not plan))

    def test_terminal_denial_does_not_repeat_ssh(self):
        from dgcloud import project

        failed = subprocess.CompletedProcess([], 1, stderr=b"4033: not authorized")
        with (
            patch.object(project.subprocess, "run", return_value=failed) as ssh,
            self.assertRaisesRegex(RuntimeError, "IAP denied"),
        ):
            project.connection(
                host(WORKER),
                {"name": "gpu", "zone": "asia-east1-b"},
            )
        ssh.assert_called_once()
