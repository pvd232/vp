"""Exercise the Mac gateway helper without contacting gcloud or reading keys."""

import io
import json
import os
import shlex
import subprocess
import sys
import tarfile
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest.mock import patch

from tools import gateway as gw
from vp import tunnel

PUBLIC = "ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAI" + "A" * 43
URL = "https://www.googleapis.com/compute/v1/"
PROJECT = "demo-project"
TUNNEL = "lab-tunnel"
ARGS = ["--project", PROJECT, "--tunnel", TUNNEL]
RESOURCE = f"projects/{PROJECT}/secrets/{TUNNEL}/versions/latest"
LOCATION = f"projects/{PROJECT}/zones/us-central1-a"
VPC = f"projects/{PROJECT}/global/networks/vp-gateway"
SUBNET = f"projects/{PROJECT}/regions/us-central1/subnetworks/vp-gateway"
ACCOUNT = f"vp-gateway@{PROJECT}.iam.gserviceaccount.com"
LAUNCHER = gw.config.Settings(project=PROJECT, account="test@example.org", label="lab")
OWNER = gw.owner_id(LAUNCHER)
DUAL = {"stackType": "IPV4_IPV6", "ipv6AccessType": "EXTERNAL"}
DIRECT = {
    "type": "DIRECT_IPV6",
    "networkTier": "PREMIUM",
    "externalIpv6": "2001:db8::1",
    "externalIpv6PrefixLength": 96,
}


class Gateway(unittest.TestCase):
    def setUp(self):
        self.resolve = self.enterContext(
            patch.object(gw.config, "resolve", return_value=LAUNCHER)
        )
        self.label = gw.worker.tunnel_label(RESOURCE)
        self.vm = {
            "id": "12345",
            "name": "vp-gateway",
            "zone": URL + LOCATION,
            "labels": {
                "vp-gateway": "managed",
                "vp-gateway-owner": OWNER,
                "vp-tunnel": self.label,
            },
            "machineType": URL + LOCATION + "/machineTypes/e2-micro",
            "status": "RUNNING",
            "scheduling": {"provisioningModel": "STANDARD", "automaticRestart": True},
            "networkInterfaces": [{"network": URL + VPC, "subnetwork": URL + SUBNET}],
            "metadata": {"items": [{"key": "block-project-ssh-keys", "value": "TRUE"}]},
            "serviceAccounts": [{"email": ACCOUNT, "scopes": [gw.SCOPE]}],
            "disks": [
                {
                    "boot": True,
                    "autoDelete": False,
                    "source": URL + LOCATION + "/disks/vp-gateway",
                }
            ],
        }
        self.nic = self.vm["networkInterfaces"][0]
        self.subnet = {
            "selfLink": URL + SUBNET,
            "network": URL + VPC,
            "stackType": "IPV4_ONLY",
        }
        self.disk = {
            "selfLink": self.vm["disks"][0]["source"],
            "sizeGb": "15",
            "type": URL + LOCATION + "/diskTypes/pd-standard",
            "sourceImage": URL
            + "projects/ubuntu-os-cloud/global/images/ubuntu-2404-noble-amd64-v1",
        }
        self.rows = [self.vm]
        self.commands = []
        self.response = PUBLIC + "\n"
        self.enterContext(patch.object(gw.subprocess, "run", side_effect=self.gcloud))

    def gcloud(self, args, *, stdin, capture_output, **kwargs):
        self.assertEqual(args[:2], ["gcloud", "compute"])
        self.assertIn(f"--project={PROJECT}", args)
        self.assertIn("--account=test@example.org", args)
        self.assertEqual(os.environ["CLOUDSDK_ACTIVE_CONFIG_NAME"], "lab")
        self.assertTrue(capture_output)
        self.commands.append(args)
        action = tuple(args[2:4])
        if action == ("networks", "subnets"):
            self.assertEqual(args[4:6], ["describe", "vp-gateway"])
            self.assertIn("--region=us-central1", args)
        elif action != ("instances", "list"):
            self.assertIn("--zone=us-central1-a", args)
            self.assertIn("vp-gateway", args)
        if action == ("instances", "list"):
            self.assertIn(
                f"--filter=(name=vp-gateway OR labels.vp-tunnel={self.label})", args
            )
            output = json.dumps(self.rows)
        elif action == ("networks", "subnets"):
            output = json.dumps(self.subnet)
        elif action == ("instances", "create"):
            self.rows = [self.vm]
            output = "12345\n"
        elif action == ("instances", "start"):
            self.vm["status"] = "RUNNING"
            output = ""
        elif action == ("instances", "describe"):
            output = json.dumps(self.vm)
        elif action == ("disks", "describe"):
            output = json.dumps(self.disk)
        elif action == ("ssh", "vp-gateway"):
            self.assertIn("--tunnel-through-iap", args)
            self.assertIn("-T", args)
            self.assertIn("-a", args)
            output = ""
            if stdin != subprocess.DEVNULL:
                with tarfile.open(fileobj=stdin) as archive:
                    self.assertEqual(archive.getnames(), gw.worker.tools())
                    self.assertIn("vp/tunnel.py", archive.getnames())
                    self.assertIn(
                        "vp/scripts/desktop-commander.package-lock.json",
                        archive.getnames(),
                    )
                cmd = next(arg for arg in args if arg.startswith("--command="))
                self.script = shlex.split(cmd.split("=", 1)[1])
                output = self.response
        else:
            self.fail(f"Unexpected command {action}")
        return subprocess.CompletedProcess(args, 0, output.encode(), b"hidden")

    def test_project_and_tunnel_are_required_before_profile_lookup(self):
        for args in ([], ["--project", PROJECT], ["--tunnel", TUNNEL]):
            with (
                self.subTest(args=args),
                redirect_stderr(io.StringIO()),
                self.assertRaises(SystemExit) as error,
            ):
                gw.main(args)
            self.assertEqual(error.exception.code, 2)
        self.resolve.assert_not_called()
        self.assertFalse(self.commands)

    def test_reuse_running_gateway_with_previous_secret_name(self):
        resource = f"projects/{PROJECT}/secrets/vp-gateway/versions/latest"
        self.label = gw.worker.tunnel_label(resource)
        self.vm["labels"]["vp-tunnel"] = self.label
        with redirect_stdout(io.StringIO()) as out:
            gw.main(["--project", PROJECT, "--tunnel", "vp-gateway"])
        self.assertEqual(out.getvalue(), PUBLIC + "\n")
        self.assertEqual(self.script[-3:], ["12345", resource, f"{PROJECT} {OWNER}"])
        self.assertFalse(any(cmd[3] in ("create", "start") for cmd in self.commands))

    def test_create_and_install(self):
        self.rows = []
        result = io.StringIO()
        with redirect_stdout(result):
            gw.main(ARGS)
        self.resolve.assert_called_once_with()
        self.assertEqual(result.getvalue(), PUBLIC + "\n")
        self.assertTrue(
            {
                "--network=vp-gateway",
                "--subnet=vp-gateway",
                "--no-address",
                "--stack-type=IPV4_ONLY",
                f"--service-account={ACCOUNT}",
                "--metadata=block-project-ssh-keys=TRUE",
                "--provisioning-model=STANDARD",
                "--machine-type=e2-micro",
                "--boot-disk-size=15GB",
                "--boot-disk-type=pd-standard",
                "--image-family=ubuntu-2404-lts-amd64",
                "--image-project=ubuntu-os-cloud",
                "--scopes=cloud-platform",
                f"--labels=vp-gateway=managed,vp-tunnel={self.label},vp-gateway-owner={OWNER}",
            }.issubset(self.commands[2])
        )
        self.assertEqual(self.script[-3:], ["12345", RESOURCE, f"{PROJECT} {OWNER}"])
        script = self.script[2]
        for snippet in (
            "tar -xf -",
            "/snap/bin/gcloud",
            'if [ ! -e "$key" ]',
            "ssh-keygen -q -t ed25519",
            "vp/tunnel.py setup",
            "systemctl enable",
        ):
            self.assertIn(snippet, script)

    def test_spot_stops_and_reuses(self):
        self.vm["scheduling"] = {
            "provisioningModel": "SPOT",
            "automaticRestart": False,
            "instanceTerminationAction": "STOP",
        }
        self.rows = []
        gw.provision(PROJECT, True, TUNNEL)
        self.assertIn("--instance-termination-action=STOP", self.commands[2])
        self.rows = [self.vm]
        self.vm["status"] = "TERMINATED"
        gw.provision(PROJECT, True, TUNNEL)
        gw.provision(PROJECT, True, TUNNEL)
        actions = [cmd[3] for cmd in self.commands]
        self.assertEqual(actions.count("create"), 1)
        self.assertEqual(actions.count("start"), 1)

    def test_new_external_subnet_auto_or_explicit_stack(self):
        self.subnet.update(DUAL)
        for flags, dual in (([], True), (["--ipv6"], True), (["--no-ipv6"], False)):
            with self.subTest(flags=flags), patch.dict(self.nic):
                self.rows = []
                self.commands.clear()
                if dual:
                    self.nic.update(DUAL, ipv6AccessConfigs=[DIRECT])
                with redirect_stdout(io.StringIO()):
                    gw.main([*ARGS, *flags])
                create = next(cmd for cmd in self.commands if cmd[3] == "create")
                self.assertIn("--no-address", create)
                self.assertIn(
                    "--stack-type=IPV4_IPV6" if dual else "--stack-type=IPV4_ONLY",
                    create,
                )
                self.assertEqual("--ipv6-network-tier=PREMIUM" in create, dual)

    def test_incompatible_subnet_rejected_before_create(self):
        self.rows = []
        for changes, request in (
            ({}, True),
            ({"stackType": "IPV6_ONLY"}, None),
            ({"stackType": "IPV4_IPV6"}, None),
            ({**DUAL, "ipv6AccessType": "INTERNAL"}, None),
            ({"network": URL + VPC.replace(PROJECT, "other-project")}, None),
            ({"selfLink": URL + SUBNET.replace("us-central1", "us-east1")}, None),
        ):
            with (
                self.subTest(changes=changes),
                patch.dict(self.subnet, changes),
                self.assertRaises(gw.GatewayError),
            ):
                gw.provision(PROJECT, False, TUNNEL, request)
        self.assertTrue(all(cmd[3] in ("list", "subnets") for cmd in self.commands))

    def test_reuse_detects_existing_stack_and_rejects_explicit_change(self):
        for dual in (False, True):
            with self.subTest(dual=dual), patch.dict(self.nic):
                self.commands.clear()
                if dual:
                    self.nic.update(DUAL, ipv6AccessConfigs=[DIRECT])
                self.vm["status"] = "TERMINATED"
                with self.assertRaises(gw.GatewayError):
                    gw.provision(PROJECT, False, TUNNEL, not dual)
                self.assertTrue(
                    all(
                        cmd[2] == "instances" and cmd[3] in ("list", "describe")
                        for cmd in self.commands
                    )
                )
                self.assertEqual(gw.provision(PROJECT, False, TUNNEL), PUBLIC)
                self.assertEqual(gw.provision(PROJECT, False, TUNNEL, dual), PUBLIC)
                self.assertFalse(any(cmd[2] == "networks" for cmd in self.commands))

    def test_drift_across_create_or_start_stops_before_ssh(self):
        self.rows = []
        self.subnet.update(DUAL)
        # The new VM came back IPv4-only despite a dual-stack creation request.
        with self.assertRaises(gw.GatewayError):
            gw.provision(PROJECT, False, TUNNEL)
        self.vm["status"] = "TERMINATED"

        def changed(args, **kwargs):
            if args[3] == "start":
                self.nic.update(DUAL, ipv6AccessConfigs=[DIRECT])
            return self.gcloud(args, **kwargs)

        with (
            patch.object(gw.subprocess, "run", side_effect=changed),
            self.assertRaises(gw.GatewayError),
        ):
            gw.provision(PROJECT, False, TUNNEL)
        self.assertFalse(any(cmd[2] == "ssh" for cmd in self.commands))

    def test_dual_stack_rejects_unexpected_access(self):
        self.nic.update(DUAL, ipv6AccessConfigs=[DIRECT])
        for changes in (
            {"accessConfigs": [{"type": "ONE_TO_ONE_NAT"}]},
            {"ipv6AccessType": "INTERNAL"},
            {"ipv6Address": "fd00::1"},
            {"stackType": "IPV6_ONLY"},
            {"ipv6AccessConfigs": []},
            {"ipv6AccessConfigs": [DIRECT, DIRECT]},
            {"ipv6AccessConfigs": [{"type": "ONE_TO_ONE_NAT"}]},
            {"ipv6AccessConfigs": [{**DIRECT, "networkTier": "STANDARD"}]},
            {"ipv6AccessConfigs": [{**DIRECT, "externalIpv6PrefixLength": 64}]},
            {"ipv6AccessConfigs": [{**DIRECT, "natIP": "192.0.2.1"}]},
        ):
            with (
                self.subTest(changes=changes),
                patch.dict(self.nic, changes),
                self.assertRaises(gw.GatewayError),
            ):
                gw.provision(PROJECT, False, TUNNEL)
        self.assertFalse(any(cmd[2] == "ssh" for cmd in self.commands))

    def test_owner_label_required_in_inventory_and_description(self):
        self.vm["status"] = "TERMINATED"
        good = dict(self.vm, labels=self.vm["labels"].copy())
        del self.vm["labels"]["vp-gateway-owner"]
        for rows in ([self.vm], [good]):
            self.rows = rows
            with self.assertRaises(gw.GatewayError):
                gw.provision(PROJECT, False, TUNNEL)
        self.assertTrue(all(cmd[3] in ("list", "describe") for cmd in self.commands))

    def test_recheck_exclusive_id_before_ssh_after_create_or_reuse(self):
        other = dict(self.vm, name="worker")
        for create in (True, False):
            for late in ([], [dict(self.vm, id="67890")], [self.vm, other]):
                self.rows = [] if create else [self.vm]

                def changed(args, rows=late, **kwargs):
                    if args[2] == "disks":
                        self.rows = rows
                    return self.gcloud(args, **kwargs)

                with (
                    self.subTest(create=create, rows=len(late)),
                    patch.object(gw.subprocess, "run", side_effect=changed),
                    self.assertRaises(gw.GatewayError),
                ):
                    gw.provision(PROJECT, False, TUNNEL)
        self.assertFalse(any(cmd[2] == "ssh" for cmd in self.commands))

    def test_reservation_race_during_iap_probe_stops_before_upload(self):
        def changed(args, **kwargs):
            if args[2] == "ssh":
                self.rows = [self.vm, dict(self.vm, name="worker")]
            return self.gcloud(args, **kwargs)

        with (
            patch.object(gw.subprocess, "run", side_effect=changed),
            self.assertRaises(gw.GatewayError),
        ):
            gw.provision(PROJECT, False, TUNNEL)
        self.assertEqual(sum(cmd[2] == "ssh" for cmd in self.commands), 1)
        self.assertFalse(hasattr(self, "script"))

    def test_refuse_drift_before_start_or_ssh(self):
        self.vm["status"] = "TERMINATED"
        nic = self.vm["networkInterfaces"][0]
        for obj, key, bad in (
            (self.vm, "labels", {}),
            (self.vm, "metadata", {}),
            (self.vm["labels"], "vp-tunnel", "other"),
            (self.vm["labels"], "vp-gateway-owner", "other"),
            (self.vm, "zone", URL + LOCATION.replace(PROJECT, "other-project")),
            (nic, "network", URL + VPC.replace(PROJECT, "other-project")),
            (nic, "subnetwork", URL + SUBNET.replace(PROJECT, "other-project")),
            (
                self.vm["disks"][0],
                "source",
                self.disk["selfLink"].replace(PROJECT, "other-project"),
            ),
            (nic, "network", URL + "global/networks/default"),
            (nic, "subnetwork", URL + "regions/us-central1/subnetworks/default"),
            (nic, "accessConfigs", [{"type": "ONE_TO_ONE_NAT"}]),
            (nic, "ipv6AccessConfigs", [{}]),
            (
                self.vm["serviceAccounts"][0],
                "email",
                ACCOUNT.replace(PROJECT, "other-project"),
            ),
            (self.vm, "machineType", "e2-medium"),
            (self.vm["scheduling"], "provisioningModel", "SPOT"),
            (self.disk, "sizeGb", "16"),
            (self.disk, "sourceImage", "other"),
        ):
            with (
                self.subTest(key=key),
                patch.dict(obj, {key: bad}),
                self.assertRaises(gw.GatewayError),
            ):
                gw.provision(PROJECT, False, TUNNEL)
        self.assertTrue(all(cmd[3] in ("list", "describe") for cmd in self.commands))

    def test_refuse_replacement_or_reserved_tunnel(self):
        for rows in (
            [dict(self.vm, id="67890")],
            [self.vm, dict(self.vm, name="worker")],
        ):
            self.rows = rows
            with self.assertRaises(gw.GatewayError):
                gw.provision(PROJECT, False, TUNNEL)
        self.assertTrue(all(cmd[3] in ("list", "describe") for cmd in self.commands))

    def test_wrong_launcher_stops_before_gcloud(self):
        for launcher in (
            gw.config.Settings(project="other-project", account=LAUNCHER.account),
            gw.config.Settings(project=PROJECT, account=LAUNCHER.service_account),
        ):
            with (
                patch.object(gw.config, "resolve", return_value=launcher),
                self.assertRaises(gw.GatewayError),
            ):
                gw.provision(PROJECT, False, TUNNEL)
        self.assertFalse(self.commands)

    def test_retry_iap_before_streaming_package(self):
        def starting(args, **kwargs):
            if args[2] == "ssh" and not any(cmd[2] == "ssh" for cmd in self.commands):
                self.commands.append(args)
                return subprocess.CompletedProcess(args, 255, b"", b"hidden")
            return self.gcloud(args, **kwargs)

        with (
            patch.object(gw.subprocess, "run", side_effect=starting),
            patch.object(gw.time, "sleep") as sleep,
        ):
            self.assertEqual(gw.provision(PROJECT, False, TUNNEL), PUBLIC)
            sleep.assert_called_once()
        self.assertEqual(self.script[-3:-1], ["12345", RESOURCE])

    def test_fail_closed_and_redact(self):
        out = io.StringIO()
        with redirect_stderr(out), redirect_stdout(out):
            for args in (
                ["--project", "other-project", "--tunnel", TUNNEL],
                ["--project", PROJECT, "--tunnel", "sk-hidden"],
            ):
                with self.assertRaises(SystemExit):
                    gw.main(args)
            self.assertEqual(self.commands, [])
            self.response = "hidden\n" + PUBLIC
            with self.assertRaises(SystemExit):
                gw.main(ARGS)
            self.commands.clear()
            with (
                patch.object(
                    gw.subprocess,
                    "run",
                    return_value=subprocess.CompletedProcess([], 1, b"[]", b"hidden"),
                ) as run,
                self.assertRaises(SystemExit),
            ):
                gw.main(ARGS)
            run.assert_called_once()
        self.assertNotIn("hidden", out.getvalue())


class Installer(unittest.TestCase):
    """Exercise the remote shell in a fake home with no network or privileges."""

    def setUp(self):
        self.home = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.root = self.home / "tools/vp"
        self.archive = gw.worker.package(self.home)
        self.unit = self.home / "unit"
        (self.home / "expected").write_text(tunnel.unit("tester", RESOURCE))

    def run_install(self, owner=OWNER):
        # The first setup stops just after tee creates the unit.
        stubs = r"""
hostname() { echo vp-gateway; }
curl() { echo 12345; }
id() { echo tester; }
flock() { :; }
sudo() { shift; "$@"; }
systemctl() { echo "$1" >> "$HOME/actions"; }
ssh-keygen() {
    if [ "$1" = -q ]; then echo placeholder > "$key"; else echo "$PUBLIC"; fi
}
run_python() {
    case "$2" in
        -) "$PYTHON" "$@" ;;
        */tunnel_tools.py) mkdir "$4" ;;
        vp/tunnel.py)
            if [ ! -e "$unit" ]; then cat "$HOME/expected" > "$unit"; exit 35; fi
            cmp -s "$HOME/expected" "$unit" ;;
        *) exit 99 ;;
    esac
}
"""
        script = (
            gw.INSTALL.replace("/snap/bin/gcloud", "true")
            .replace("/etc/systemd/system/vp-tunnel.service", '"$HOME/unit"')
            .replace("/usr/bin/python3", "run_python")
        )
        with self.archive.open("rb") as stream:
            return subprocess.run(
                [
                    "bash",
                    "-c",
                    stubs + script,
                    "gateway",
                    "12345",
                    RESOURCE,
                    f"{PROJECT} {owner}",
                ],
                env={
                    "HOME": str(self.home),
                    "PUBLIC": PUBLIC,
                    "PATH": "/usr/bin:/bin",
                    "PYTHON": sys.executable,
                },
                stdin=stream,
                capture_output=True,
                check=False,
            )

    def test_retry_after_unit_creation_and_repair_old_mode(self):
        first = self.run_install()
        self.assertEqual(first.returncode, 35, first.stderr)
        self.assertEqual(self.unit.stat().st_mode & 0o777, 0o644)
        self.unit.chmod(0o600)
        key = self.home / ".ssh/id_ed25519"
        before = key.stat().st_ino
        retry = self.run_install()
        self.assertEqual(retry.returncode, 0, retry.stderr)
        self.assertEqual(retry.stdout.decode().strip(), PUBLIC)
        self.assertEqual(key.stat().st_ino, before)
        self.assertEqual(self.unit.stat().st_mode & 0o777, 0o644)
        self.assertEqual(
            (self.home / "actions").read_text().splitlines(),
            ["daemon-reload", "enable", "is-active"],
        )

    def test_owner_or_unit_mismatch_leaves_install_untouched(self):
        self.assertEqual(self.run_install().returncode, 35)
        marker = self.root / "vp/marker"
        marker.touch()
        self.unit.chmod(0o600)
        self.assertNotEqual(self.run_install("a" * 32).returncode, 0)
        self.assertTrue(marker.exists())
        self.unit.write_text("foreign service")
        self.assertNotEqual(self.run_install().returncode, 0)
        self.assertTrue(marker.exists())
        self.assertEqual(self.unit.stat().st_mode & 0o777, 0o600)
        self.assertFalse((self.home / "actions").exists())
