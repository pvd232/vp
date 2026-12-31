"""Regression checks for the three independent launch optimizations."""

import copy
import tempfile
import unittest
from dataclasses import replace
from pathlib import Path
from unittest.mock import Mock, patch

from tests.test_vp import GATEWAY, GPU, Simulated, placement
from vp import leases, network, project
from vp.cloud import ApiError


class MultiplexTests(unittest.TestCase):
    def test_private_transport_reused_and_closed_even_on_failure(self):
        cloud = Mock(project="demo", account="alice@example.com")
        vm = {"name": "worker", "zone": "us-west4-a"}
        with patch.object(
            project.subprocess, "run", return_value=Mock(returncode=0)
        ) as run:
            with (
                self.assertRaisesRegex(RuntimeError, "setup failed"),
                project.multiplex() as path,
            ):
                self.assertEqual(Path(path).parent.stat().st_mode & 0o777, 0o700)
                _, _, flags = project.connection(cloud, vm, control_path=path)
                self.assertIn("ControlMaster=auto", flags)
                self.assertIn("ControlPath=" + path, flags)
                self.assertIn("ControlPersist=60", flags)
                self.assertIn("ControlPath=" + path, run.call_args.args[0])
                Path(path).touch()
                raise RuntimeError("setup failed")
            self.assertEqual(
                run.call_args.args[0], ["ssh", "-S", path, "-O", "exit", "localhost"]
            )
            self.assertFalse(Path(path).parent.exists())
            self.assertNotIn("ControlMaster=auto", project.connection(cloud, vm)[2])


class RegionalCloud(Simulated):
    def __init__(self):
        super().__init__()
        self.zone = None
        self.regional_error = None
        self.regional_payload = None

    def call(self, path, method="GET", body=None, missing=False):
        if path == "/regions/us-east4":
            return {
                "zones": ["zones/us-east4-a", "zones/us-east4-b", "zones/us-east4-c"]
            }
        if "bulkInsert" in path:
            self.regional_payload = body
            if self.regional_error:
                self.attempts.append(path)
                if isinstance(self.regional_error, Exception):
                    raise self.regional_error
                return {
                    "name": "regional",
                    "error": {"errors": [{"code": self.regional_error}]},
                }
            self.zone = "us-east4-c"
            properties = copy.deepcopy(body["instanceProperties"])
            zonal = {
                **properties,
                "name": next(iter(body["perInstanceProperties"])),
                "machineType": f"zones/{self.zone}/machineTypes/g2-standard-4",
                "guestAccelerators": [
                    {
                        "acceleratorType": f"zones/{self.zone}/acceleratorTypes/nvidia-l4",
                        "acceleratorCount": 1,
                    }
                ],
            }
            for i, disk in enumerate(zonal["disks"]):
                disk["initializeParams"]["diskName"] = zonal["name"] + (
                    "-1" if i else ""
                )
            result = super().call(f"/zones/{self.zone}/instances", "POST", zonal)
            self.attempts[-1] = path
            return result
        if method == "POST" and "/instances?" in path:
            self.zone = path.split("/")[2]
        if (
            method == "GET"
            and path.startswith("/zones/")
            and path.split("/")[2] != self.zone
        ):
            return None
        return super().call(path, method, body, missing)


class RegionalTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.enterContext(patch.object(leases, "STATE", Path(temp.name)))
        self.enterContext(patch.object(network, "ensure", return_value=GATEWAY))
        self.cloud = RegionalCloud()
        self.req = replace(GPU, model="STANDARD", prefer_ready_network=True)
        self.report = {
            "project": self.cloud.project,
            "ranked": [placement("us-east4-a"), placement("us-east4-c")],
            "excluded": {},
        }

    def test_exactly_one_gpu_with_boot_disk_and_provider_selected_zone(self):
        record = leases.admit(self.cloud, self.req, self.report)
        self.assertEqual(record["zone"], "us-east4-c")
        self.assertEqual(len(self.cloud.attempts), 1)
        self.assertIn("bulkInsert", self.cloud.attempts[0])
        body = self.cloud.regional_payload
        self.assertEqual(body["count"], "1")
        self.assertEqual(body["minCount"], "1")
        self.assertEqual(body["perInstanceProperties"], {record["name"]: {}})
        self.assertEqual(
            body["locationPolicy"]["locations"]["zones/us-east4-b"],
            {"preference": "DENY"},
        )
        properties = body["instanceProperties"]
        self.assertEqual(properties["machineType"], self.req.machine)
        self.assertNotIn("diskName", properties["disks"][0]["initializeParams"])
        self.assertEqual(len(properties["disks"]), 1)
        self.assertEqual(
            leases.release(self.cloud, record["name"])["status"], "released"
        )

    def test_spot_tries_the_fast_ranked_zone_then_regional_after_stockout(self):
        req = replace(self.req, model="SPOT", seconds=3600)
        report = {
            **self.report,
            "ranked": [
                placement("us-east4-a"),
                placement("us-east4-b"),
                placement("us-east4-c"),
            ],
        }
        record = leases.admit(self.cloud, req, report)
        self.assertEqual(record["zone"], "us-east4-a")
        self.assertEqual(len(self.cloud.attempts), 1)
        self.assertNotIn("bulkInsert", self.cloud.attempts[0])
        leases.release(self.cloud, record["name"])
        self.cloud.attempts.clear()
        self.cloud.failure = "ZONE_RESOURCE_POOL_EXHAUSTED"
        record = leases.admit(self.cloud, req, report)
        self.assertEqual(record["zone"], "us-east4-c")
        self.assertEqual(len(self.cloud.attempts), 2)
        self.assertNotIn("bulkInsert", self.cloud.attempts[0])
        self.assertIn("bulkInsert", self.cloud.attempts[1])
        leases.release(self.cloud, record["name"])

    def test_definitive_rejection_falls_back_but_uncertainty_does_not(self):
        self.cloud.regional_error = ApiError(403, "regional permission denied")
        record = leases.admit(self.cloud, self.req, self.report)
        self.assertEqual(record["zone"], "us-east4-a")
        self.assertEqual(len(self.cloud.attempts), 2)
        self.assertEqual(record["attempts"][0]["status"], "failed")
        leases.release(self.cloud, record["name"])
        self.cloud.attempts.clear()
        self.cloud.regional_error = TimeoutError("unknown regional outcome")
        with self.assertRaisesRegex(TimeoutError, "unknown regional outcome"):
            leases.admit(self.cloud, self.req, self.report)
        self.assertEqual(len(self.cloud.attempts), 1)
        self.assertIn("bulkInsert", self.cloud.attempts[0])
