"""Exercise private staging, exclusive transfer and lease replay entirely in memory."""

import copy
import json
import os
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

from tests import test_preemption
from tests.test_vp import GATEWAY, GPU, Simulated, placement
from tests.test_worker import WorkerCase
from vp import leases, lifecycle, network, preempt, project, regional
from vp.cloud import ApiError
from vp.ownership import attribute, owner_id

OPTIONS = {
    "service_account": "vp-continuation@example-project.iam.gserviceaccount.com",
    "disk_gib": 120,
    "image": "projects/example-project/global/images/regional-safe",
    "image_id": "456",
    "repository": "approved/data",
    "token_secret": "projects/example-project/secrets/hub/versions/7",
}
ZONE = "asia-east1-a"
OPERATION = "b" * 32


class RegionalMounts(unittest.TestCase):
    """Run the seal script with no host tools or mount privileges available."""

    def setUp(self):
        self.home = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        tools = self.home / "tools/vp"
        tools.mkdir(parents=True)
        (tools / "launch-project").write_text("rico\n")
        self.projects = self.home / "projects"
        self.project = f"{self.projects}/rico/lean/.lake"
        self.sibling = f"{self.projects}/viper/lean/.lake"
        self.first = f"{self.project} 8:1 /opt/vp-seed/project-lake"
        self.second = f"{self.sibling} 8:1 /opt/vp-seed/viper-lake"
        self.stub("lsblk", "echo 8:1")
        self.stub("realpath", 'echo "${!#}"')
        self.stub("id", "echo 1001")
        self.stub(
            "findmnt",
            """
case "$*" in
    "-nro SOURCE -M $HOME/projects") echo /dev/disk/by-id/google-vp-workspace ;;
    "-rn -M /mnt/vp-cache -o MAJ:MIN,FSROOT") echo '8:1 /' ;;
    "-rnR -M $HOME/projects -o TARGET,MAJ:MIN,FSROOT")
        echo "$HOME/projects 8:2 /"
        if [[ -n $BINDS ]]; then echo "$BINDS"; fi ;;
    "-rnR -M $HOME/projects -o TARGET") echo "$HOME/projects" ;;
    *) exit 2 ;;
esac
""",
        )
        self.stub(
            "sudo",
            """
case $2 in
    blkid) echo aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa ;;
    umount) [[ $3 == -- && $# == 4 ]] || exit 2
        echo "unmount $4"
        [[ $4 != "$BUSY" ]] ;;
    unshare) echo sealed ;;
    *) exit 2 ;;
esac
""",
        )

    def stub(self, name, script):
        path = self.home / name
        path.write_text("#!/bin/bash\nset -eu\n" + script + "\n")
        path.chmod(0o700)

    def seal(self, *binds, busy=""):
        return subprocess.run(
            ["/bin/bash", "-x", regional.SCRIPT.with_name("regional.sh"), "seal"],
            env={
                "HOME": str(self.home),
                "PATH": str(self.home),
                "VIPER_STAGING_BUCKET": "vp-stage-" + "a" * 32,
                "VIPER_HF_REPOSITORY": "owner/data",
                "BINDS": "\n".join(binds),
                "BUSY": busy,
            },
            text=True,
            capture_output=True,
            check=False,
        )

    def test_busy_bind_stops_seal_and_retry_skips_detached_mount(self):
        first = self.seal(self.first, self.second, busy=self.sibling)
        self.assertNotEqual(first.returncode, 0)
        self.assertEqual(
            first.stdout.splitlines(),
            [
                "unmount " + self.project,
                "unmount " + self.sibling,
            ],
            first.stderr,
        )
        retry = self.seal(self.second)
        self.assertEqual(retry.returncode, 0, retry.stderr)
        self.assertEqual(
            retry.stdout.splitlines(), ["unmount " + self.sibling, "sealed"]
        )
        self.assertEqual(self.seal().stdout, "sealed\n")

    def test_busy_submitted_workspace_rechecks_before_detach(self):
        record = {"name": "vp-cpu-1-2", "handoff": {"submitted": True}}
        busy = subprocess.CompletedProcess([], 32, stderr="target is busy")
        done = subprocess.CompletedProcess([], 0)
        with (
            patch("vp.project.ssh_route", return_value=(["ssh"], [])),
            patch("vp.regional.time.sleep") as sleep,
            patch("vp.regional.subprocess.run", side_effect=[busy, done]) as run,
        ):
            regional._unmount(None, record)
            self.assertEqual(run.call_count, 2)
            sleep.assert_called_once_with(10)
            run.side_effect = [busy] * 4
            with self.assertRaisesRegex(RuntimeError, "Workspace still busy"):
                regional._unmount(None, record)

    def test_verify_every_bind_before_unmount(self):
        for bad in (
            self.first,
            self.second.replace("8:1", "8:3"),
            self.second.replace("viper-lake", "project-lake"),
            self.second.replace(".lake", "other"),
        ):
            with self.subTest(bad=bad):
                result = self.seal(self.first, bad)
                self.assertNotEqual(result.returncode, 0)
                self.assertEqual(result.stdout, "")


class RegionalCloud(Simulated):
    def __init__(self):
        super().__init__()
        self.firewall = None
        self.firewall_posts = []
        self.subnet = {
            "selfLink": self.link("/regions/asia-east1/subnetworks/default"),
            "network": self.link("/global/networks/default"),
        }
        self.effective = {}
        self.regional_effective = {}
        self.cpu_boot = self.work = self.cpu = self.bucket = None
        self.items = []
        self.access = {}
        self.probes = []
        self.boot_requests = []
        self.events = []
        self.requests = []
        self.insert_error = None
        self.guest = None
        self.policy = {"etag": "abc", "bindings": []}
        self.insertion = {"name": "cpu-insert", "status": "PENDING", "targetId": "99"}

    def link(self, path):
        return f"https://www.googleapis.com/compute/v1/projects/{self.project}{path}"

    def call(self, path, method="GET", body=None, missing=False):
        if path == "/regions/asia-east1/subnetworks/default":
            return self.subnet
        if path == "/global/networks/default/getEffectiveFirewalls":
            return {"firewalls": [self.firewall], **self.effective}
        if path.startswith(
            "/regions/asia-east1/firewallPolicies/getEffectiveFirewalls?"
        ):
            from urllib.parse import parse_qs

            if parse_qs(path.split("?")[1]) != {
                "network": [self.link("/global/networks/default")]
            }:
                raise AssertionError(path)
            return self.regional_effective
        if path == "/global/firewalls" and method == "POST":
            self.firewall_posts.append(body)
            self.firewall = copy.deepcopy(body)
            self.firewall.update(
                selfLink=self.link(path + "/" + body["name"]),
                network=self.link("/global/networks/default"),
            )
            return {"name": "firewall"}
        if path == "/global/firewalls/vp-publisher-deny-ingress-vp-continuation":
            return self.firewall
        if path == regional.TROUBLESHOOT:
            probe = body["accessTuple"]
            self.probes.append(probe)
            principal = probe["principal"]
            expected = (
                "CAN_ACCESS"
                if principal == OPTIONS["service_account"]
                else "CANNOT_ACCESS"
            )
            result = self.access.get((principal, probe["permission"]), expected)
            return (
                result if isinstance(result, dict) else {"overallAccessState": result}
            )
        if path.endswith(OPTIONS["image"]):
            return {"id": "456", "status": "READY"}
        if "/disks?requestId=" in path:
            self.boot_requests.append(path)
            self.cpu_boot = dict(
                body,
                id=str(1000 + len(self.boot_requests)),
                status="READY",
                sourceImageId="456",
                selfLink=self.link(f"/zones/{ZONE}/disks/" + body["name"]),
                users=[],
            )
            return {"name": "boot"}
        if "/disks/vp-continue-" in path:
            return self.cpu_boot
        if path.startswith(project.STORAGE):
            if method == "POST":
                self.events.append("bucket")
                self.bucket = dict(
                    body,
                    timeCreated="first",
                    projectNumber="123",
                    locationType="region",
                )
                return self.bucket
            if "/o?" in path:
                return {"items": self.items}
            if "/iam" in path:
                if method == "PUT":
                    self.policy = body
                return self.policy
            return self.bucket
        if path.endswith("-work"):
            return self.work
        if "/operations/" in path:
            return self.insertion
        if "detachDisk" in path:
            self.events.append("detach")
            self.vm["disks"].pop()
            self.work["users"] = []
            return {"name": "detach"}
        if "vp-continue-" in path:
            if "getGuestAttributes" in path:
                return self.guest
            if method == "DELETE":
                self.events.append("retire")
                self.cpu = None
                self.work["users"] = []
                return {"name": "retire"}
            if method == "POST":
                self.events.append("restart")
                return {"name": "restart"}
            return self.cpu
        if method == "POST" and "instances?" in path:
            if body["name"].startswith("vp-continue-"):
                self.events.append("insert")
                self.requests.append((path, copy.deepcopy(body)))
                if self.insert_error:
                    error, self.insert_error = self.insert_error, None
                    raise error
                return self.insertion
            self.events.append("gpu")
            result = super().call(path, method, body, missing)
            self.vm.update(zone=ZONE, status="RUNNING")
            extra = self.vm["disks"][-1]
            init = extra["initializeParams"]
            extra["source"] = self.link(f"/zones/{ZONE}/disks/" + init["diskName"])
            self.work = {
                "name": init["diskName"],
                "selfLink": extra["source"],
                "zone": ZONE,
                "id": "77",
                "sizeGb": init["diskSizeGb"],
                "labels": init["labels"],
                "users": [self.link(f"/zones/{ZONE}/instances/" + body["name"])],
            }
            return result
        if method == "DELETE":
            self.events.append("release")
        return super().call(path, method, body, missing)

    def boot(self):
        self.cpu = copy.deepcopy(self.requests[-1][1])
        self.cpu["networkInterfaces"][0]["network"] = self.link(
            "/global/networks/default"
        )
        self.cpu.update(id="99", status="TERMINATED", lastStartTimestamp="start")
        self.cpu["disks"][0]["source"] = self.link(
            f"/zones/{ZONE}/disks/" + self.cpu["name"]
        )
        self.work["users"] = [self.link(f"/zones/{ZONE}/instances/" + self.cpu["name"])]

        self.cpu_boot["users"] = self.work["users"]


class Regional(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.enterContext(patch.object(leases, "STATE", Path(tmp.name)))
        self.enterContext(patch.object(network, "ensure", return_value=GATEWAY))
        self.enterContext(patch.object(project, "project_number", return_value="123"))
        self.cloud = RegionalCloud()
        self.bindings = self.enterContext(
            patch.object(network, "bindings", return_value=[])
        )
        self.enterContext(
            patch.object(
                lifecycle,
                "inventory",
                side_effect=lambda _: [self.cloud.vm] if self.cloud.vm else [],
            )
        )
        self.enterContext(patch.object(lifecycle, "clear"))
        self.enterContext(patch.object(regional, "supervise"))
        self.unmount = self.enterContext(
            patch.object(
                regional,
                "_unmount",
                side_effect=lambda *_: self.cloud.events.append("unmount"),
            )
        )
        self.save = self.enterContext(
            patch.object(
                lifecycle, "save_one", return_value="saved · 123 · handoff " + OPERATION
            )
        )

    def launch(self):
        record = leases.admit(
            self.cloud,
            GPU,
            {
                "project": self.cloud.project,
                "code_project": "rico",
                "handoff": OPTIONS,
                "ranked": [placement(ZONE)],
                "excluded": {},
            },
        )
        self.path = leases.path_for(record["name"], owner_id(self.cloud))
        self.name = record["name"]
        return record

    def read(self):
        return json.loads(self.path.read_text())

    def release(self):
        lifecycle.manage(self.cloud, "release", self.name)

    def test_release(self):
        stage = self.launch()["handoff"]
        self.assertEqual(self.cloud.bucket["location"], "asia-east1")
        self.assertEqual(stage["disk_id"], "77")
        self.assertFalse(self.cloud.vm["disks"][-1]["autoDelete"])
        self.assertNotIn(OPTIONS["token_secret"], str(self.cloud.vm))
        self.release()
        self.assertTrue(self.save.call_args.kwargs["handoff"])
        self.assertEqual(
            self.cloud.events,
            ["gpu", "bucket", "unmount", "detach", "insert", "release"],
        )
        self.assertEqual(self.read()["status"], "released")
        self.assertEqual(self.read()["handoff"]["operation"], OPERATION)
        path, cpu = self.cloud.requests[0]
        self.assertTrue(path.startswith(f"/zones/{ZONE}/instances?"))
        self.assertEqual(cpu["serviceAccounts"][0]["email"], OPTIONS["service_account"])
        self.assertFalse(cpu["disks"][1]["autoDelete"])
        self.assertEqual(cpu["disks"][1]["source"], stage["source"])
        self.assertNotIn("onHostMaintenance", cpu["scheduling"])
        self.assertEqual(cpu["scheduling"]["instanceTerminationAction"], "STOP")
        self.assertNotIn("tags", cpu)
        self.assertEqual(
            cpu["networkInterfaces"],
            [
                {
                    "network": "projects/example-project/global/networks/default",
                    "subnetwork": "projects/example-project/regions/asia-east1/subnetworks/default",
                    "stackType": "IPV4_ONLY",
                    "accessConfigs": [
                        {"name": "External NAT", "type": "ONE_TO_ONE_NAT"}
                    ],
                }
            ],
        )
        script = attribute(cpu, "startup-script")
        self.assertIn("VIPER_HF_TOKEN_SECRET=" + OPTIONS["token_secret"], script)
        self.assertIn(
            'viper.execution._offload_worker "$root" --regional "$VP_OPERATION"', script
        )
        self.assertIn("export VIPER_STAGING_BUCKET=" + stage["bucket"], script)
        self.assertIn("/opt/vp-regional/bin/python", script)
        self.assertNotIn(".venv", script)
        self.assertIn("unshare --mount --propagation private", script)
        self.assertLess(script.index("tmpfs /home"), script.index('mkdir -m755 "$home"'))
        self.assertIn("noexec,nosuid,nodev", script)
        subprocess.run(["bash", "-n"], input=script, text=True, check=True)
        self.release()
        self.assertEqual(len(self.cloud.requests), 1)
        self.save.assert_called_once()

    def test_publisher_firewall_and_no_gateway(self):
        stage = self.launch()["handoff"]
        self.assertEqual(stage["publisher_network"], "external-ipv4")
        self.assertNotIn("accessConfigs", self.cloud.vm["networkInterfaces"][0])
        self.assertIsNone(self.cloud.firewall)
        network.ensure.reset_mock()
        self.release()
        self.assertEqual(
            self.cloud.firewall_posts,
            [
                {
                    "name": "vp-publisher-deny-ingress-vp-continuation",
                    "network": "projects/example-project/global/networks/default",
                    "direction": "INGRESS",
                    "priority": 0,
                    "disabled": False,
                    "targetServiceAccounts": [OPTIONS["service_account"]],
                    "sourceRanges": ["0.0.0.0/0"],
                    "denied": [{"IPProtocol": "all"}],
                }
            ],
        )
        self.cloud.boot()
        self.release()
        self.assertIn("restart", self.cloud.events)
        self.assertEqual(len(self.cloud.firewall_posts), 1)
        network.ensure.assert_not_called()

    def test_publisher_external_ip_constraint_retries_on_cloud_nat(self):
        self.launch()
        network.ensure.reset_mock()
        self.cloud.insert_error = ApiError(
            412,
            "Constraint constraints/compute.vmExternalIpAccess violated for project",
        )
        self.release()
        (first, direct), (retry, private) = self.cloud.requests
        self.assertTrue(direct["networkInterfaces"][0]["accessConfigs"])
        self.assertFalse(private["networkInterfaces"][0].get("accessConfigs"))
        self.assertEqual(
            private["networkInterfaces"][0]["subnetwork"], GATEWAY["subnet"]
        )
        network.ensure.assert_called_once()
        stage = self.read()["handoff"]
        self.assertEqual(stage["publisher_network"], "cloud-nat")
        prefix = f"/zones/{ZONE}/instances?requestId="
        self.assertTrue(first.startswith(prefix) and first != prefix)
        self.assertTrue(stage["insert_request"])
        self.assertEqual(retry, prefix + stage["insert_request"])
        self.assertNotEqual(first, retry)
        self.assertEqual(private["name"], direct["name"])
        self.assertEqual(private["disks"], direct["disks"])

    def test_completed_external_ip_refusal_retries_privately(self):
        self.launch()
        network.ensure.reset_mock()
        network.ensure.return_value = dict(
            GATEWAY, subnet=self.cloud.subnet["selfLink"]
        )
        self.release()
        self.release()  # The original insert is still pending.
        self.assertEqual(len(self.cloud.requests), 1)
        network.ensure.assert_not_called()

        refused = dict(
            self.cloud.insertion,
            status="DONE",
            error={
                "errors": [
                    {
                        "code": "CONDITION_NOT_MET",
                        "message": "Constraint constraints/compute.vmExternalIpAccess violated",
                    }
                ]
            },
        )
        self.cloud.insertion = {
            "name": "private-insert",
            "status": "PENDING",
            "targetId": "100",
        }
        original = self.cloud.call

        def reconcile(path, *args, **kwargs):
            if path == f"/zones/{ZONE}/operations/cpu-insert":
                return refused
            return original(path, *args, **kwargs)

        with patch.object(self.cloud, "call", side_effect=reconcile):
            self.release()
        (first, direct), (retry, private) = self.cloud.requests
        self.assertNotEqual(first, retry)
        self.assertTrue(direct["networkInterfaces"][0]["accessConfigs"])
        self.assertFalse(private["networkInterfaces"][0].get("accessConfigs"))
        self.assertEqual(private["disks"], direct["disks"])
        network.ensure.assert_called_once()
        stage = self.read()["handoff"]
        self.assertEqual(stage["publisher_network"], "cloud-nat")
        self.assertEqual(stage["insert_operation"], "private-insert")
        self.assertEqual(stage["cpu_id"], "100")

    def test_cloud_nat_fallback_rechecks_firewall_before_restart(self):
        self.launch()
        network.ensure.return_value = dict(
            GATEWAY, subnet=self.cloud.subnet["selfLink"]
        )
        self.cloud.insert_error = ApiError(
            412, "Constraint constraints/compute.vmExternalIpAccess violated"
        )
        self.release()
        self.assertEqual(self.read()["handoff"]["publisher_network"], "cloud-nat")
        self.cloud.boot()
        nic = self.cloud.cpu["networkInterfaces"][0]
        for key in ("network", "subnetwork"):
            with patch.dict(nic, {key: "unexpected"}), self.assertRaises(RuntimeError):
                self.release()
        with (
            patch.dict(self.cloud.firewall, disabled=True),
            self.assertRaisesRegex(ValueError, "firewall"),
        ):
            self.release()
        self.assertNotIn("restart", self.cloud.events)
        self.release()
        self.assertEqual(self.cloud.events.count("restart"), 1)

    def test_unrelated_publisher_insert_precondition_does_not_retry(self):
        self.launch()
        network.ensure.reset_mock()
        self.cloud.insert_error = ApiError(
            412,
            "Constraint constraints/compute.trustedImageProjects violated for project",
        )
        with self.assertRaisesRegex(ApiError, "trustedImageProjects"):
            self.release()
        self.assertEqual(len(self.cloud.requests), 1)
        network.ensure.assert_not_called()
        self.assertEqual(self.read()["handoff"]["publisher_network"], "external-ipv4")

    def test_firewall_readback_blocks_insert_and_rejects_drift(self):
        self.launch()
        original = self.cloud.wait

        def wait(scope, op, **kwargs):
            if scope == "/global":
                self.cloud.firewall["disabled"] = True
            return original(scope, op, **kwargs)

        with (
            patch.object(self.cloud, "wait", side_effect=wait),
            self.assertRaisesRegex(ValueError, "firewall"),
        ):
            self.release()
        self.assertFalse(self.cloud.requests)
        self.cloud.firewall["disabled"] = False
        for change in (
            {"name": "other"},
            {
                "selfLink": "projects/other/global/firewalls/"
                + self.cloud.firewall["name"]
            },
            {"network": "projects/other/global/networks/default"},
            {"priority": 1},
            {"direction": "EGRESS"},
            {"sourceRanges": ["10.0.0.0/8"]},
            {"destinationRanges": ["10.0.0.0/8"]},
            {"targetServiceAccounts": [self.cloud.service_account]},
            {"targetTags": ["other"]},
            {"allowed": [{"IPProtocol": "tcp"}]},
            {"denied": [{"IPProtocol": "tcp"}]},
        ):
            with (
                self.subTest(change=change),
                patch.dict(self.cloud.firewall, change),
                self.assertRaisesRegex(ValueError, "firewall"),
            ):
                self.release()
        self.assertFalse(self.cloud.requests)
        self.assertEqual(len(self.cloud.firewall_posts), 1)

    def test_publisher_subnet_checked_on_insert_replacement_and_restart(self):
        self.launch()
        wrong = self.cloud.link("/global/networks/other")
        with (
            patch.dict(self.cloud.subnet, network=wrong),
            self.assertRaisesRegex(ValueError, "subnet"),
        ):
            self.release()
        self.assertFalse(self.cloud.requests)
        self.release()
        self.cloud.insertion.update(status="DONE", error={"message": "stockout"})
        with (
            patch.dict(self.cloud.subnet, network=wrong),
            self.assertRaisesRegex(ValueError, "subnet"),
        ):
            self.release()
        self.assertEqual(len(self.cloud.requests), 1)
        self.release()
        self.cloud.boot()
        with (
            patch.dict(self.cloud.subnet, selfLink="other"),
            self.assertRaisesRegex(ValueError, "subnet"),
        ):
            self.release()
        self.assertNotIn("restart", self.cloud.events)

    def test_effective_policies_checked_before_insert_and_restart(self):
        self.launch()
        with (
            patch.dict(self.cloud.effective, firewalls=[]),
            self.assertRaisesRegex(ValueError, "not effective"),
        ):
            self.release()
        override = {"rules": [{"direction": "INGRESS", "action": "allow"}]}
        for scope in (self.cloud.effective, self.cloud.regional_effective):
            for policy in (override, {}, {"rules": [{}]}):
                with (
                    patch.dict(scope, firewallPolicys=[policy]),
                    self.assertRaisesRegex(ValueError, "firewall"),
                ):
                    self.release()
        self.assertFalse(self.cloud.requests)
        self.cloud.effective["firewallPolicys"] = [
            {
                "rules": [
                    {"direction": "INGRESS", "action": "goto_next"},
                    {"direction": "EGRESS", "action": "allow"},
                    {"direction": "INGRESS", "action": "deny"},
                ]
            }
        ]
        self.release()
        self.cloud.boot()
        self.cloud.regional_effective["firewallPolicys"] = [override]
        with self.assertRaisesRegex(ValueError, "firewall"):
            self.release()
        self.assertNotIn("restart", self.cloud.events)

    def test_publisher_resume_rechecks_firewall_and_interface(self):
        self.launch()
        self.release()
        self.cloud.boot()
        for status in ("RUNNING", "TERMINATED"):
            self.cloud.cpu["status"] = status
            with (
                patch.dict(self.cloud.firewall, priority=100),
                self.assertRaisesRegex(ValueError, "firewall"),
            ):
                self.release()
        nic = self.cloud.cpu["networkInterfaces"][0]
        for change in (
            {"network": "projects/other/global/networks/default"},
            {"subnetwork": "projects/other/regions/asia-east1/subnetworks/default"},
            {"accessConfigs": []},
            {"accessConfigs": nic["accessConfigs"] * 2},
            {"accessConfigs": [{"name": "External NAT", "type": "OTHER"}]},
            {"stackType": "IPV4_IPV6"},
            {"ipv6AccessConfigs": [{}]},
        ):
            with (
                self.subTest(change=change),
                patch.dict(nic, change),
                self.assertRaises(RuntimeError),
            ):
                self.release()
        self.assertNotIn("restart", self.cloud.events)
        self.cloud.firewall = None
        self.release()
        self.assertEqual(len(self.cloud.firewall_posts), 2)
        self.assertIn("restart", self.cloud.events)

    def test_publisher_rejects_unknown_mode_and_wrong_identity_before_creation(self):
        record = self.launch()
        for change in (
            {"publisher_network": "unknown"},
            {"service_account": "vp-continuation@other.iam.gserviceaccount.com"},
            {"gpu_account": OPTIONS["service_account"]},
        ):
            with patch.dict(record["handoff"], change), self.assertRaises(ValueError):
                regional._gateway(self.cloud, record)
        self.assertIsNone(self.cloud.firewall)

    def test_unmarked_lease_keeps_private_publisher_on_nat(self):
        record = self.launch()
        del record["handoff"]["publisher_network"]
        record["nat"] = "existing"
        leases.save(record)
        network.ensure.reset_mock()
        self.release()
        network.ensure.assert_called_once_with(self.cloud, "asia-east1", "existing")
        self.cloud.boot()
        nic = self.cloud.cpu["networkInterfaces"][0]
        self.assertNotIn("accessConfigs", nic)
        with patch.dict(nic, accessConfigs=[{}]), self.assertRaises(RuntimeError):
            self.release()
        self.release()
        self.assertEqual(network.ensure.call_count, 2)
        self.assertIsNone(self.cloud.firewall)

    def test_stage_rejects(self):
        record = self.launch()
        for item, mutation in [
            (self.cloud.bucket, {"location": "US"}),
            (self.cloud.bucket, {"locationType": "dual-region"}),
            (self.cloud.bucket, {"timeCreated": "replacement"}),
            (self.cloud.work, {"zone": "asia-east1-c"}),
            (self.cloud.work, {"id": "88"}),
            (self.cloud.work, {"multiWriter": True}),
            (self.cloud.work, {"users": [*self.cloud.work["users"], "second"]}),
            (self.cloud.vm["disks"][-1], {"autoDelete": True}),
            (self.cloud.vm["disks"][-1], {"mode": "READ_ONLY"}),
        ]:
            with self.subTest(mutation=mutation), patch.dict(item, mutation):
                with self.assertRaises(RuntimeError):
                    self.release()
                self.save.assert_not_called()
        self.assertEqual(self.cloud.removals, 0)
        self.assertEqual(self.read(), record)

    def test_replica_zones(self):
        stage = {
            "scope": "/regions/asia-east1",
            "region": "asia-east1",
            "cpu_zone": "asia-east1-b",
        }
        disk = {"region": "asia-east1", "replicaZones": [ZONE, "asia-east1-b"]}
        regional.check_placement(stage, disk, ZONE)
        for zone in ("asia-east1-c", "us-east1-a"):
            with self.assertRaises(RuntimeError):
                regional.check_placement(dict(stage, cpu_zone=zone), disk, ZONE)

    def test_nonempty_stage_blocks_launch(self):
        self.cloud.items = [{"name": "stale"}]
        with self.assertRaisesRegex(RuntimeError, "empty"):
            self.launch()
        self.assertEqual(self.cloud.removals, 1)
        self.assertFalse(self.cloud.policy["bindings"])

    def test_no_ambient_or_shared_identity(self):
        for change in (
            {"service_account": self.cloud.service_account},
            {"token_secret": "hf_test"},
            {"token": "never"},
            {"disk_gib": False},
        ):
            with self.assertRaises(ValueError):
                regional.settings(self.cloud, {**OPTIONS, **change})

    def test_empty_release_retains_workspace_without_cpu(self):
        stage = self.launch()["handoff"]
        self.save.return_value = (
            "saved · 0123456789ab · 443 VIPER pointers · gs://source-bucket · "
            + regional.empty_receipt(stage["bucket"])
        )
        with patch("builtins.print") as output:
            self.release()
            self.assertIn(stage["disk"], str(output.call_args_list))
            self.assertIn("gs://" + stage["bucket"], str(output.call_args_list))
            self.release()
        self.assertEqual(self.read()["status"], "released")
        self.assertEqual(self.read()["handoff"]["empty_save"], "0123456789ab")
        self.assertNotIn("operation", self.read()["handoff"])
        self.assertEqual(self.cloud.events, ["gpu", "bucket", "release"])
        self.assertFalse(self.cloud.boot_requests or self.cloud.requests)
        regional.supervise.assert_not_called()
        self.save.assert_called_once()

    def test_empty_release_reconciles_lost_gpu_delete_response(self):
        stage = self.launch()["handoff"]
        self.save.return_value = (
            "saved · 0123456789ab · gs://source-bucket · "
            + regional.empty_receipt(stage["bucket"])
        )
        original = self.cloud.call

        def lost(path, method="GET", body=None, **kwargs):
            result = original(path, method, body, **kwargs)
            if method == "DELETE" and path.endswith("/instances/" + self.name):
                raise TimeoutError("lost GPU delete response")
            return result

        with (
            patch.object(self.cloud, "call", side_effect=lost),
            self.assertRaisesRegex(TimeoutError, "lost GPU delete"),
        ):
            self.release()
        self.assertIsNone(self.cloud.vm)
        self.assertEqual(self.read()["status"], "allocated")
        self.assertEqual(self.read()["handoff"]["empty_save"], "0123456789ab")
        self.release()
        self.assertEqual(self.read()["status"], "released")
        self.assertEqual(self.cloud.events, ["gpu", "bucket", "release"])
        self.assertEqual(self.cloud.work["id"], stage["disk_id"])
        self.assertEqual(self.cloud.bucket["name"], stage["bucket"])
        self.assertFalse(self.cloud.boot_requests or self.cloud.requests)
        self.save.assert_called_once()
        regional.supervise.assert_not_called()

    def test_empty_requires_verified_source_and_empty_staging(self):
        stage = self.launch()["handoff"]
        receipt = regional.empty_receipt(stage["bucket"])
        saved = "saved · 0123456789ab · gs://source-bucket · "
        for message in (
            receipt,
            saved + regional.empty_receipt("other"),
            "partial · " + saved + receipt,
            "saved · 0123456789ab · " + receipt,
            saved + "GitHub pending 0123456789ab · " + receipt,
        ):
            self.save.return_value = message
            with (
                self.subTest(message=message),
                self.assertRaisesRegex(RuntimeError, "cancelled"),
            ):
                self.release()
        self.cloud.items = [{"name": "unaccounted"}]
        self.save.return_value = saved + receipt
        with self.assertRaisesRegex(RuntimeError, "empty staging"):
            self.release()
        self.assertNotIn("empty_save", self.read()["handoff"])
        self.assertEqual(self.cloud.events, ["gpu", "bucket"])

    def interrupted_empty_release(self):
        stage = self.launch()["handoff"]
        self.save.return_value = (
            "saved · 0123456789ab · gs://source-bucket · "
            + regional.empty_receipt(stage["bucket"])
        )
        with (
            patch.object(leases, "release", side_effect=RuntimeError("interrupted")),
            self.assertRaisesRegex(RuntimeError, "interrupted"),
        ):
            self.release()
        self.assertEqual(self.read()["handoff"]["empty_save"], "0123456789ab")

    def test_stop_invalidates_empty_save_before_restart(self):
        self.interrupted_empty_release()

        def change(cloud, record, action, body=None):
            if action == "stop":
                cloud.vm.update(
                    status="TERMINATED", lastStopTimestamp="2026-11-13T12:01:00Z"
                )
            elif action == "setScheduling":
                cloud.vm["scheduling"] = body
            else:
                self.assertEqual(action, "start")
                self.assertNotIn("empty_save", self.read()["handoff"])
                cloud.vm.update(
                    status="RUNNING", lastStartTimestamp="2026-11-13T12:02:00Z"
                )
            return cloud.vm

        with (
            patch.object(lifecycle, "change", side_effect=change),
            patch.object(lifecycle, "connect"),
        ):
            lifecycle.manage(self.cloud, "stop", self.name)
            self.assertNotIn("empty_save", self.read()["handoff"])
            lifecycle.manage(self.cloud, "start", self.name)
        self.assertEqual(self.read()["status"], "allocated")
        self.assertNotIn("empty_save", self.read()["handoff"])
        self.cloud.vm = self.cloud.disk = None
        with self.assertRaisesRegex(RuntimeError, "expired without confirmed handoff"):
            self.release()
        self.assertEqual(self.read()["status"], "allocated")
        regional.supervise.assert_not_called()

    def test_start_reconciles_provider_restart_after_empty_save(self):
        self.interrupted_empty_release()
        self.cloud.vm["lastStartTimestamp"] = "2026-11-13T12:02:00Z"
        with patch.object(lifecycle, "connect"):
            lifecycle.manage(self.cloud, "start", self.name)
        self.assertNotIn("empty_save", self.read()["handoff"])
        self.assertEqual(
            self.read()["boot"], leases.timestamp(self.cloud.vm["lastStartTimestamp"])
        )

    def test_failed_release_after_provider_restart_invalidates_empty_save(self):
        self.interrupted_empty_release()
        self.cloud.vm["lastStartTimestamp"] = "2026-11-13T12:02:00Z"

        def fail_save(*args, **kwargs):
            self.assertNotIn("empty_save", self.read()["handoff"])
            raise RuntimeError("new work not saved")

        self.save.side_effect = fail_save
        with self.assertRaisesRegex(RuntimeError, "new work not saved"):
            self.release()
        self.cloud.vm = self.cloud.disk = None
        with self.assertRaisesRegex(RuntimeError, "expired without confirmed handoff"):
            self.release()
        self.assertEqual(self.read()["status"], "allocated")
        self.assertEqual(self.cloud.events, ["gpu", "bucket"])

    def test_empty_receipt_is_not_reused_on_live_gpu(self):
        self.interrupted_empty_release()
        # A transient missing response must not authorize a later live DELETE.
        with (
            patch.object(
                leases,
                "resources",
                side_effect=[(None, None), (self.cloud.vm, self.cloud.disk)],
            ),
            self.assertRaisesRegex(RuntimeError, "fresh save"),
        ):
            self.release()
        self.assertNotIn("empty_save", self.read()["handoff"])
        self.save.side_effect = RuntimeError("admission failed")
        with self.assertRaisesRegex(RuntimeError, "admission failed"):
            self.release()
        self.assertEqual(self.save.call_count, 2)
        self.assertEqual(self.cloud.events, ["gpu", "bucket"])

    def test_empty_reconciliation_rejects_gpu_during_removal_confirmation(self):
        self.interrupted_empty_release()
        self.cloud.vm["lastStartTimestamp"] = "2026-11-13T12:02:00Z"
        absent = (None, None)
        live = (self.cloud.vm, self.cloud.disk)
        with (
            patch.object(
                leases, "resources", side_effect=[absent, absent, live, absent]
            ),
            patch.object(leases.time, "sleep"),
            self.assertRaisesRegex(RuntimeError, "fresh save"),
        ):
            self.release()
        self.assertNotIn("empty_save", self.read()["handoff"])
        self.cloud.vm = self.cloud.disk = None
        with self.assertRaisesRegex(RuntimeError, "expired without confirmed handoff"):
            self.release()
        self.assertEqual(self.read()["status"], "allocated")
        self.assertEqual(self.cloud.events, ["gpu", "bucket"])
        self.save.assert_called_once()
        regional.supervise.assert_not_called()

    def test_no_transfer_without_durable_admission(self):
        self.launch()
        for message in (
            "partial · saved · 123 · handoff " + OPERATION,
            "saved · 123",
            "skipped · clean checkout",
            "saved · handoff bogus",
        ):
            self.save.return_value = message
            with self.assertRaisesRegex(RuntimeError, "cancelled"):
                self.release()
        self.assertEqual(self.cloud.events, ["gpu", "bucket"])
        self.assertNotIn("operation", self.read()["handoff"])

    def test_submitted_publication_starts_only_after_release(self):
        record = self.launch()
        record["handoff"].update(submitted=True, publisher_network="ipv6")
        leases.save(record)
        self.save.return_value = (
            "saved · 123456789abc · 0 tracked changes · gs://recovery · GCS only · "
            "VIPER complete · 1 resident · handoff " + OPERATION
        )
        self.release()
        self.assertEqual(self.cloud.events, ["gpu", "bucket", "unmount", "detach", "release"])
        with patch.object(regional, "_publisher_firewall"):
            regional.transfer(self.cloud, self.read())
        self.assertEqual(self.cloud.events[-1], "insert")
        self.save.assert_called_once()

    def test_replay_after_unmount_failure(self):
        self.launch()
        self.unmount.side_effect = RuntimeError("busy")
        with self.assertRaisesRegex(RuntimeError, "busy"):
            self.release()
        self.assertEqual(self.cloud.removals, 0)
        self.unmount.side_effect = None
        self.release()
        self.save.assert_called_once()
        self.assertEqual(len(self.cloud.requests), 1)

    def test_compute_admin_with_verified_access_can_launch(self):
        self.bindings.return_value = [
            {
                "role": "roles/compute.instanceAdmin.v1",
                "members": ["serviceAccount:" + self.cloud.service_account],
            }
        ]
        self.assertEqual(self.launch()["handoff"]["disk_id"], "77")
        self.assertTrue(self.cloud.probes)

    def test_secret_project_cannot_be_silently_replaced(self):
        options = dict(OPTIONS, token_secret="projects/other/secrets/hub/versions/7")
        with self.assertRaisesRegex(ValueError, "isolation"):
            regional.check_isolation(self.cloud, options)
        self.assertFalse(self.cloud.probes)

    def test_partial_visibility_requires_explicit_allow_evidence(self):
        gpu = self.cloud.service_account
        cpu = OPTIONS["service_account"]
        project_name = "//cloudresourcemanager.googleapis.com/projects/example-project"
        secret = "//secretmanager.googleapis.com/projects/123/secrets/hub"
        account = f"//iam.googleapis.com/projects/123/serviceAccounts/{cpu}"
        denied = "ALLOW_ACCESS_STATE_NOT_GRANTED"
        granted = "ALLOW_ACCESS_STATE_GRANTED"
        unknown = "ALLOW_ACCESS_STATE_UNKNOWN_INFO"

        def evidence(state, *policies):
            return {
                "overallAccessState": "UNKNOWN_INFO",
                "allowPolicyExplanation": {
                    "allowAccessState": state,
                    "explainedPolicies": [
                        {"fullResourceName": name, "allowAccessState": access}
                        for name, access in policies
                    ],
                },
            }

        scope = (project_name, denied)
        target = (secret, denied)
        ancestor = ("", unknown)
        read = "secretmanager.versions.access"
        self.cloud.access = {
            (gpu, "resourcemanager.projects.setIamPolicy"): evidence(
                unknown, scope, ancestor
            ),
            (gpu, "iam.serviceAccounts.actAs"): evidence(
                unknown, (account, denied), scope, ancestor
            ),
            (gpu, read): evidence(denied, target, scope, ancestor),
            (cpu, read): evidence(granted, (secret, granted), ancestor),
        }
        regional.check_isolation(self.cloud, OPTIONS)
        self.assertEqual(
            {probe["fullResourceName"] for probe in self.cloud.probes},
            {project_name, secret, account},
        )
        for result in (
            evidence(denied, target, ancestor),
            evidence(denied, scope, ancestor),
            evidence(granted, target, scope),
            evidence(unknown, target, scope, ("", granted)),
            evidence(unknown, target, scope, (secret, unknown)),
        ):
            self.cloud.access[gpu, read] = result
            with (
                self.subTest(result=result),
                self.assertRaisesRegex(ValueError, "isolation"),
            ):
                regional.check_isolation(self.cloud, OPTIONS)
        del self.cloud.access[gpu, read]
        self.cloud.access[cpu, read] = {
            **evidence(granted, (secret, granted), ancestor),
            "denyPolicyExplanation": {"denyAccessState": "DENY_ACCESS_STATE_DENIED"},
        }
        with self.assertRaisesRegex(ValueError, "isolation"):
            regional.check_isolation(self.cloud, OPTIONS)
        self.cloud.access[cpu, read] = evidence(unknown, scope, ancestor)
        with self.assertRaisesRegex(ValueError, "isolation"):
            regional.check_isolation(self.cloud, OPTIONS)

    def test_unsafe_and_ambiguous_access_block_before_gpu(self):
        gpu = self.cloud.service_account
        for user, permission, state in (
            (gpu, "secretmanager.versions.access", "CAN_ACCESS"),
            (gpu, "iam.serviceAccounts.actAs", "CAN_ACCESS"),
            (gpu, "iam.serviceAccounts.getAccessToken", "UNKNOWN_INFO"),
            (gpu, "resourcemanager.projects.setIamPolicy", "UNKNOWN_CONDITIONAL"),
            (
                OPTIONS["service_account"],
                "secretmanager.versions.access",
                "CANNOT_ACCESS",
            ),
        ):
            self.cloud.access = {(user, permission): state}
            with (
                self.subTest(permission=permission),
                self.assertRaisesRegex(ValueError, "isolation"),
            ):
                self.launch()
        self.assertFalse(self.cloud.events)
        self.assertFalse(
            any(":access" in p["fullResourceName"] for p in self.cloud.probes)
        )

    def test_release_checks_permissions_once_per_lease_lock(self):
        self.launch()
        self.cloud.probes.clear()
        self.release()
        checks = [(p["principal"], p["permission"]) for p in self.cloud.probes]
        self.assertTrue(checks)
        self.assertEqual(len(checks), len(set(checks)))

    def test_permission_and_gpu_identity_drift_stop_release(self):
        self.launch()
        self.cloud.access[
            (self.cloud.service_account, "iam.serviceAccounts.signJwt")
        ] = "CAN_ACCESS"
        with self.assertRaisesRegex(RuntimeError, "isolation"):
            self.release()
        self.cloud.access.clear()
        self.cloud.vm["serviceAccounts"][0]["email"] = OPTIONS["service_account"]
        with self.assertRaisesRegex(RuntimeError, "GPU service account"):
            self.release()
        self.save.assert_not_called()
        self.assertFalse(self.cloud.boot_requests)

    def test_lost_cpu_rebuilds_only_disposable_boot(self):
        self.launch()
        self.release()
        self.cloud.boot()
        self.cloud.guest = {"variableValue": "75\nRetry after 2000"}
        with patch.object(regional.time, "time", return_value=1000):
            self.release()
            self.cloud.guest = {}
            self.release()
            self.assertNotIn("restart", self.cloud.events)
            self.cloud.cpu = self.cloud.cpu_boot = None
            self.cloud.work["users"] = []
            self.cloud.insertion["status"] = "DONE"
            self.release()
            self.assertEqual(len(self.cloud.requests), 1)
        before = self.read()["handoff"]
        self.release()
        after = self.read()["handoff"]
        self.assertEqual(len(set(self.cloud.boot_requests)), 2)
        self.assertNotEqual(before["boot_id"], after["boot_id"])
        self.assertNotEqual(before["insert_request"], after["insert_request"])
        for key in ("operation", "source", "disk_id", "created", "bucket", "image_id"):
            self.assertEqual(before[key], after[key])
        self.assertEqual(self.cloud.requests[0][1], self.cloud.requests[1][1])
        self.assertEqual(self.cloud.events.count("detach"), 1)
        self.save.assert_called_once()

    def test_no_boot_rotation_for_pending_insert_or_replaced_disk(self):
        self.launch()
        self.release()
        self.cloud.cpu_boot["id"] = "12345"
        self.release()
        self.cloud.insertion["status"] = "DONE"
        with self.assertRaisesRegex(RuntimeError, "boot disk"):
            self.release()
        self.assertEqual(len(self.cloud.boot_requests), 1)
        self.assertEqual(len(self.cloud.requests), 1)
        self.assertEqual(self.read()["handoff"]["boot_id"], "1001")

    def test_cpu_restart_rechecks_access_and_reuses_uncertain_request(self):
        self.launch()
        self.release()
        self.cloud.boot()
        self.cloud.guest = {"variableValue": "75"}
        self.cloud.access[(self.cloud.service_account, "iam.serviceAccounts.actAs")] = (
            "CAN_ACCESS"
        )
        with self.assertRaisesRegex(ValueError, "isolation"):
            self.release()
        self.assertNotIn("restart", self.cloud.events)
        self.cloud.access.clear()
        urls = []
        original = self.cloud.call

        def lose(path, *args, **kwargs):
            if "/start?" in path:
                urls.append(path)
                if len(urls) in (1, 3):
                    raise TimeoutError("lost")
            return original(path, *args, **kwargs)

        with patch.object(self.cloud, "call", side_effect=lose):
            with self.assertRaises(TimeoutError):
                self.release()
            self.release()
            self.cloud.cpu["lastStartTimestamp"] = "second"
            with self.assertRaises(TimeoutError):
                self.release()
            self.cloud.cpu["lastStartTimestamp"] = "third"
            self.release()
        self.assertEqual(len(urls), 4)
        self.assertEqual(urls[0], urls[1])
        self.assertNotEqual(urls[2], urls[3])

    def test_retry_after_gpu_release(self):
        self.launch()
        self.release()
        self.cloud.insertion.update(status="DONE", error={"message": "stockout"})
        with patch.object(self.cloud, "call", wraps=self.cloud.call) as call:

            def replace_failed(path, method="GET", body=None, **kwargs):
                if "/operations/" in path:
                    return {"status": "DONE", "error": {"message": "failed"}}
                return RegionalCloud.call(self.cloud, path, method, body, **kwargs)

            call.side_effect = replace_failed
            self.cloud.insertion = {"name": "second", "targetId": "99"}
            self.release()
        first, second = self.cloud.requests
        self.assertNotEqual(first[0], second[0])
        self.assertEqual(first[1], second[1])
        self.save.assert_called_once()
        self.cloud.boot()
        self.cloud.guest = {"variableValue": f"75\nRetry after {time.time() + 1000}"}
        self.release()
        self.assertNotIn("restart", self.cloud.events)
        self.cloud.guest = {"variableValue": "75\nRetry after 1"}
        self.release()
        self.assertEqual(self.cloud.events.count("restart"), 1)
        self.cloud.guest = {"variableValue": "0\ncomplete"}
        self.release()
        self.assertEqual(self.cloud.events.count("retire"), 1)
        self.assertEqual(self.read()["handoff"]["cpu_exit"], 0)
        self.assertEqual(self.cloud.work["id"], "77")

    def test_refuse_replaced_cpu_or_extra_writer(self):
        self.launch()
        self.release()
        self.cloud.boot()
        self.cloud.guest = {"variableValue": "0"}
        for obj, change in (
            (self.cloud.cpu, {"id": "100"}),
            (
                self.cloud.cpu,
                {"serviceAccounts": [{"email": self.cloud.service_account}]},
            ),
            (self.cloud.work, {"users": ["changed"]}),
            (self.cloud.cpu["disks"][-1], {"autoDelete": True}),
        ):
            with patch.dict(obj, change), self.assertRaises(RuntimeError):
                self.release()
        self.assertNotIn("retire", self.cloud.events)

    def test_quota_retries_are_bounded(self):
        from urllib.error import HTTPError

        from vp.cloud import TROUBLESHOOT, ApiError, Cloud
        from vp.config import Settings

        with patch.object(Cloud, "refresh"):
            client = Cloud(Settings(project=self.cloud.project, account=self.cloud.account))
        client.token = "test"
        with (
            patch("urllib.request.urlopen", side_effect=[
                HTTPError(TROUBLESHOOT, 429, "quota", {}, None) for _ in range(3)
            ]) as send,
            patch("time.sleep") as wait,
            self.assertRaisesRegex(ApiError, "quota"),
        ):
            client.call(TROUBLESHOOT, "POST", {})
        self.assertEqual(send.call_count, 3)
        self.assertEqual(wait.call_count, 2)

    def test_explicit_private_config(self):
        from vp import cli

        path = leases.STATE.resolve() / "settings.json"
        _, args = cli.parse_cli(["gpu", "demo", "--handoff", str(path)])
        self.assertEqual(args.handoff, path)
        self.assertIsNone(cli.parse_cli(["gpu", "demo"])[1].handoff)
        path.write_text(json.dumps(OPTIONS))
        path.chmod(0o600)
        self.assertEqual(regional.load(self.cloud, path), OPTIONS)
        self.assertFalse(self.cloud.probes)  # Admission handles live IAM checks.
        path.chmod(0o644)
        with self.assertRaises(ValueError):
            regional.load(self.cloud, path)
        path.chmod(0o600)
        path.write_text(json.dumps(dict(OPTIONS, image_id="789")))
        with self.assertRaisesRegex(ValueError, "image"):
            regional.load(self.cloud, path)
        path.write_text(json.dumps(OPTIONS))
        (path.parent / ".git").mkdir()
        with self.assertRaises(ValueError):
            regional.load(self.cloud, path)

    def test_credentialed_vm_requires_trusted_image(self):
        self.launch()
        self.unmount.side_effect = RuntimeError("busy")
        with self.assertRaisesRegex(RuntimeError, "busy"):
            self.release()
        self.cloud.cpu_boot["sourceImageId"] = "789"
        with self.assertRaisesRegex(RuntimeError, "boot disk"):
            self.release()
        self.assertNotIn("detach", self.cloud.events)
        self.assertFalse(self.cloud.requests)

    def test_cpu_failure_retains_source(self):
        self.launch()
        self.release()
        self.cloud.boot()
        self.cloud.guest = {
            "queryValue": {
                "items": [{"namespace": "vp", "key": "exit", "value": "1\nfailed"}]
            }
        }
        self.release()
        self.release()
        self.assertEqual(self.read()["handoff"]["cpu_exit"], 1)
        self.assertEqual(self.cloud.events.count("retire"), 1)
        self.assertEqual(len(self.cloud.requests), 1)
        self.assertEqual(self.cloud.work["id"], "77")

    def test_lost_insert_response(self):
        self.launch()
        original = self.cloud.call

        def lost(path, method="GET", body=None, **kwargs):
            result = original(path, method, body, **kwargs)
            if method == "POST" and "/instances?" in path:
                raise TimeoutError("lost")
            return result

        with patch.object(self.cloud, "call", side_effect=lost):
            self.release()
        self.assertEqual(self.read()["status"], "released")
        self.release()
        self.assertEqual(len(self.cloud.requests), 2)
        self.assertEqual(*self.cloud.requests)
        self.save.assert_called_once()

    def test_gpu_lost_after_admission(self):
        self.launch()
        with (
            patch.object(regional, "_boot_disk", side_effect=TimeoutError("lost")),
            self.assertRaises(TimeoutError),
        ):
            self.release()
        stage = self.read()["handoff"]
        self.assertEqual(stage["operation"], OPERATION)
        self.assertNotIn("detach_request", stage)
        self.cloud.work.update(users=[], status="READY")
        with self.assertRaisesRegex(RuntimeError, "outside the release"):
            self.release()
        self.cloud.vm = self.cloud.disk = None
        for change in ({"id": "123"}, {"users": ["other"]}, {"status": "RESTORING"}):
            with patch.dict(self.cloud.work, change), self.assertRaises(RuntimeError):
                self.release()
        self.assertFalse(self.cloud.requests)
        self.assertFalse(self.cloud.boot_requests)

        def attach_during_setup(*args):
            self.cloud.work["users"] = ["other"]
            return GATEWAY

        with (
            patch.object(regional, "_gateway", side_effect=attach_during_setup),
            self.assertRaisesRegex(RuntimeError, "changed before CPU insertion"),
        ):
            self.release()
        self.assertFalse(self.cloud.requests)
        self.cloud.work["users"] = []
        self.release()
        self.release()
        self.save.assert_called_once()
        self.unmount.assert_not_called()
        self.assertNotIn("detach", self.cloud.events)
        self.assertEqual(len(self.cloud.requests), 1)
        self.assertEqual(
            self.cloud.requests[0][1]["disks"][1]["source"], stage["source"]
        )
        self.assertTrue(self.read()["handoff"]["gpu_lost_after_admission"])
        self.assertTrue(self.read()["handoff"]["detached"])

    def test_unscheduled_restarts_stop_without_claiming_success(self):
        self.launch()
        self.release()
        self.cloud.boot()
        for report in ("75", "", '75\n{"status":"pending"}'):
            self.cloud.guest = {"variableValue": report}
            self.cloud.cpu["lastStartTimestamp"] = report
            self.release()
        self.cloud.cpu["lastStartTimestamp"] = "final"
        for _ in range(2):
            with self.assertRaisesRegex(regional.RetryLimit, "retained disk"):
                self.release()
        self.assertEqual(self.cloud.events.count("restart"), 3)
        self.assertNotIn("retire", self.cloud.events)
        self.assertNotIn("cpu_exit", self.read()["handoff"])
        # Losing the stopped VM does not reset the persistent retry budget.
        self.cloud.cpu = self.cloud.cpu_boot = None
        self.cloud.work["users"] = []
        self.cloud.insertion["status"] = "DONE"
        with self.assertRaises(regional.RetryLimit):
            self.release()
        self.assertEqual(len(self.cloud.requests), 1)

    def test_busy_and_scheduled_retries_have_a_shared_limit(self):
        self.launch()
        self.release()
        self.cloud.boot()
        for attempt in range(regional.MAX_CPU_RETRIES):
            self.cloud.cpu["lastStartTimestamp"] = str(attempt)
            delay = 3600 if attempt % 2 else 1
            self.cloud.guest = {"variableValue": f"75\nRetry after {1000 + delay}"}
            with patch.object(regional.time, "time", return_value=1000):
                self.release()
                self.assertEqual(self.cloud.events.count("restart"), attempt)
            with patch.object(regional.time, "time", return_value=1000 + delay):
                self.release()
                self.release()
            self.assertEqual(self.cloud.events.count("restart"), attempt + 1)
        self.cloud.cpu["lastStartTimestamp"] = "last"
        with self.assertRaises(regional.RetryLimit):
            self.release()
        self.assertNotIn("unscheduled_retries", self.read()["handoff"])
        self.assertNotIn("retire", self.cloud.events)
        self.cloud.guest = {"variableValue": "1\nfailed proof"}
        self.release()
        self.assertEqual(self.read()["handoff"]["cpu_exit"], 1)

    def test_excessive_delay_never_restarts_early(self):
        self.launch()
        self.release()
        self.cloud.boot()
        self.cloud.guest = {"variableValue": f"75\nRetry after {time.time() + 90000}"}
        for _ in range(2):
            with self.assertRaisesRegex(regional.RetryLimit, "24 hours"):
                self.release()
            self.cloud.guest = None
        self.assertNotIn("restart", self.cloud.events)

    def test_lost_detach_response(self):
        self.launch()
        original = self.cloud.wait

        def lost(scope, op, **kwargs):
            if op["name"] == "detach":
                raise TimeoutError("lost")
            return original(scope, op, **kwargs)

        with (
            patch.object(self.cloud, "wait", side_effect=lost),
            self.assertRaises(TimeoutError),
        ):
            self.release()
        self.assertFalse(self.cloud.requests)
        self.release()
        self.save.assert_called_once()
        self.assertEqual(self.cloud.events.count("detach"), 1)
        self.assertEqual(len(self.cloud.requests), 1)

    def test_lost_cpu_retirement_response(self):
        self.launch()
        self.release()
        self.cloud.boot()
        self.cloud.guest = {"variableValue": "0\ncomplete"}
        with (
            patch.object(self.cloud, "wait", side_effect=TimeoutError("lost")),
            self.assertRaises(TimeoutError),
        ):
            self.release()
        self.release()
        self.assertEqual(self.read()["handoff"]["cpu_exit"], 0)
        self.assertEqual(len(self.cloud.requests), 1)

    def test_gpu_exports_stage_without_cpu_secret(self):
        from vp import worker

        record = self.launch()
        stage = record["handoff"]
        with (
            patch.object(worker.progress, "run_setup") as run,
            patch.object(worker.config, "render_for_worker", return_value=""),
        ):
            worker.install(
                (record, ["ssh"], []),
                self.path,
                None,
                cloud=SimpleNamespace(settings=None),
                seed=False,
                match="default",
            )
        command = run.call_args.args[0][-1]
        self.assertIn("VP_STAGE_BUCKET=" + stage["bucket"], command)
        self.assertNotIn(stage["token_secret"], command)
        self.assertNotIn(stage["service_account"], command)
        script = regional.SCRIPT.with_name("worker.sh").read_text()
        self.assertIn('export VIPER_STAGING_BUCKET="$VP_STAGE_BUCKET"', script)
        self.assertEqual(script.count("Environment=VIPER_STAGING_BUCKET="), 2)
        self.assertIn("vp/scripts/regional.sh", worker.tools())
        for name in ("worker.sh", "regional.sh", "continuation.sh"):
            subprocess.run(["bash", "-n", regional.SCRIPT.with_name(name)], check=True)


class Save(WorkerCase):
    managed = test_preemption.Preemption.managed
    pointer = test_preemption.Preemption.pointer
    autosave_fixture = test_preemption.Preemption.autosave_fixture
    upload_to = test_preemption.Preemption.upload_to

    def setUp(self):
        super().setUp()
        self.managed()
        self.stage = "vp-stage-" + "e" * 32
        (self.root / "launch-stage").write_text(self.stage + "\napproved/data\n")
        self.enterContext(patch.dict(os.environ, VIPER_STAGING_BUCKET=self.stage))

    def handoff(self):
        with patch.dict(
            os.environ, VP_HANDOFF="1", VIPER_HF_REPOSITORY="approved/data"
        ):
            return preempt.save_project("demo", remote=True)

    def test_empty_rechecks_after_source_backup(self):
        self.autosave_fixture()
        self.publish.return_value = regional.empty_receipt(self.stage)
        result = self.handoff()
        self.assertTrue(self.archive.is_file())
        self.assertRegex(result, r"^saved · [a-f0-9]{12} · ")
        self.assertTrue(result.endswith(" · " + regional.empty_receipt(self.stage)))
        self.assertEqual(self.publish.call_count, 2)
        self.publish.assert_called_with(
            self.repo, revision=self.revision, bucket=self.stage, verify_empty=True
        )

    def test_no_empty_fallback_for_failed_admission_or_changed_workspace(self):
        self.autosave_fixture()
        self.publish.side_effect = RuntimeError(
            "handoff requires a registered inventory"
        )
        with self.assertRaisesRegex(RuntimeError, "registered inventory"):
            self.handoff()
        self.publish.assert_called_once()
        self.publish.side_effect = [
            regional.empty_receipt(self.stage),
            "VIPER complete",
        ]
        with self.assertRaisesRegex(RuntimeError, "empty workspace receipt"):
            self.handoff()

    def test_empty_requires_complete_local_status_and_target_plan(self):
        destination = "viper://owner/models"
        status = SimpleNamespace(
            root=self.repo,
            destination=destination,
            snapshots=0,
            resident=0,
            unsaved=0,
            active_operations=0,
            pending_operations=0,
            failed_operations=0,
            ontology_records=0,
            ontology_bindings=0,
            ontology_unsaved_records=0,
            ontology_unsaved_bindings=0,
        )
        plan = SimpleNamespace(
            status="plan",
            handoff_operation=None,
            incomplete_operations=(),
            resident=0,
            unsaved=0,
            queued=0,
            pending_operations=0,
            ontology_records=0,
            ontology_bindings=0,
        )
        api = SimpleNamespace(
            workspace_status=Mock(return_value=status), save=Mock(return_value=plan)
        )
        target = object()
        with patch.object(Path, "cwd", return_value=self.repo):
            self.assertTrue(preempt._empty_workspace(api, target, destination))
            api.save.assert_called_once_with(
                root=self.repo, plan=True, handoff=True, expected_target=target
            )
            for field in ("snapshots", "ontology_records", "ontology_bindings"):
                with self.subTest(field=field), patch.object(status, field, 1):
                    self.assertFalse(preempt._empty_workspace(api, target, destination))
            for field in (
                "active_operations",
                "pending_operations",
                "failed_operations",
                "resident",
                "unsaved",
                "ontology_unsaved_bindings",
                "ontology_unsaved_records",
            ):
                with (
                    self.subTest(field=field),
                    patch.object(status, field, 1),
                    self.assertRaises(RuntimeError),
                ):
                    preempt._empty_workspace(api, target, destination)
            for field, value in (
                ("queued", 1),
                ("resident", 1),
                ("status", "incomplete"),
                ("pending_operations", 1),
                ("ontology_records", 1),
                ("incomplete_operations", ("unknown",)),
            ):
                with (
                    self.subTest(field=field),
                    patch.object(plan, field, value),
                    self.assertRaises(RuntimeError),
                ):
                    preempt._empty_workspace(api, target, destination)
            directory = self.repo / ".viper/publications" / OPERATION
            directory.mkdir(parents=True)
            with self.assertRaises(FileNotFoundError):
                preempt._empty_workspace(api, target, destination)

    def test_only_completed_zero_work_journals_are_empty(self):
        directory = self.repo / ".viper/publications" / OPERATION
        directory.mkdir(parents=True)
        path = directory / "operation.json"
        path.touch()
        (directory / "owner.lock").touch()
        (directory / "operation.lock").touch()
        target = object()
        operation = SimpleNamespace(
            status="succeeded",
            published=True,
            error=None,
            store=".viper/store",
            targets=(),
            jobs=(),
            refs=(),
            locations=(),
            terminals={},
        )
        load = Mock(return_value=operation)
        with patch.dict(
            sys.modules, {"viper._offload": SimpleNamespace(load_operation=load)}
        ):
            preempt._check_empty_journals(self.repo, target)
            load.assert_called_once_with(path)
            operation.targets = (target,)
            preempt._check_empty_journals(self.repo, target)
            for field, value in (
                ("status", "failed"),
                ("status", "running"),
                ("published", False),
                ("targets", (object(),)),
                ("jobs", ("pending",)),
                ("refs", ("source",)),
                ("locations", ("input",)),
                ("terminals", {"run": "ref"}),
                ("error", "failed"),
            ):
                with (
                    self.subTest(field=field),
                    patch.object(operation, field, value),
                    self.assertRaises(RuntimeError),
                ):
                    preempt._check_empty_journals(self.repo, target)
            (directory / "jobs").mkdir()
            (directory / "jobs/orphan.json").touch()
            with self.assertRaisesRegex(RuntimeError, "Unexpected files"):
                preempt._check_empty_journals(self.repo, target)

    def test_release_calls_once(self):
        self.autosave_fixture()
        self.publish.return_value = "VIPER complete · handoff " + OPERATION
        self.assertTrue(self.handoff().endswith(" · handoff " + OPERATION))
        self.publish.assert_called_once_with(
            self.repo,
            dry_run=False,
            revision=self.revision,
            bucket=self.stage,
            handoff=True,
        )

    def test_release_race(self):
        self.autosave_fixture()
        self.publish.return_value = "VIPER complete · handoff " + OPERATION
        backup = preempt.backup

        def race(*args, **kwargs):
            result = backup(*args, **kwargs)
            self.pointer()
            return result

        with (
            patch.object(preempt, "backup", side_effect=race),
            self.assertRaisesRegex(RuntimeError, "changed during save"),
        ):
            self.handoff()
        self.publish.assert_called_once()

    def test_rescue_rechecks(self):
        self.autosave_fixture()

        def late(*args, **kwargs):
            if kwargs.get("require_complete"):
                self.pointer()
            return ""

        self.publish.side_effect = late
        result = preempt.save_here(automatic=True, emergency=True)
        self.assertIn("VIPER handoff incomplete", result)
        self.assertEqual(self.publish.call_count, 2)
        self.assertTrue(self.publish.call_args.kwargs["require_complete"])
        self.assertNotIn("verified", " ".join(self.messages))

    def test_stage_binding(self):
        self.autosave_fixture()
        with (
            patch.dict(
                os.environ, VIPER_HF_REPOSITORY="another/dataset", VP_HANDOFF="1"
            ),
            self.assertRaisesRegex(RuntimeError, "binding changed"),
        ):
            preempt.save_project("demo", remote=True)
        self.publish.assert_not_called()
        preempt.save_here()
        self.assertTrue(
            all(
                call.kwargs["bucket"] == self.stage and not call.kwargs.get("handoff")
                for call in self.publish.call_args_list
            )
        )

    def test_viper_receipt(self):
        operation = self.repo / ".viper/publications" / OPERATION / "operation.json"
        operation.parent.mkdir(parents=True)
        operation.touch()
        result = SimpleNamespace(
            status="complete",
            handoff_operation=operation,
            pending_operations=0,
            resident=1,
            queued=1,
        )

        def save(*, handoff, expected_target, **kwargs):
            self.assertTrue(handoff)
            self.assertEqual(expected_target.repository.bucket, self.stage)
            return SimpleNamespace(result=result)

        target = (self.stage, "viper", "viper://owner/models")
        cloud = SimpleNamespace(
            GcsRepository=SimpleNamespace,
            PublicationTarget=SimpleNamespace,
            ViperCloudDestination=SimpleNamespace,
        )
        with (
            patch.dict(
                sys.modules,
                {
                    "viper": SimpleNamespace(
                        api=SimpleNamespace(
                            save=save,
                            workspace_status=lambda root: SimpleNamespace(
                                root=root,
                                destination=target[2],
                                snapshots=1,
                            ),
                        )
                    ),
                    "viper.cloud": cloud,
                },
            ),
            patch.object(Path, "cwd", return_value=self.repo),
            patch("builtins.print") as output,
        ):
            preempt.save_viper(False, target, handoff=True)
            self.assertTrue(
                output.call_args.args[0].endswith(" · handoff " + OPERATION)
            )
            operation.unlink()
            operation.symlink_to(self.config)
            with self.assertRaisesRegex(RuntimeError, "durable"):
                preempt.save_viper(False, target, handoff=True)
