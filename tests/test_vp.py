"""No credentials or cloud access. Exercise the real advisor and lease code."""

import io
import json
import runpy
import sys
import tempfile
import time
import unittest
from pathlib import Path
from threading import Barrier
from unittest.mock import Mock, patch

from vp import capacity_advisor as ca
from vp import leases, network, pricing, progress
from vp.cloud import ApiError, Cloud
from vp.config import Settings

CPU = ca.Request("cpu", "STANDARD", 14400)
GPU = ca.Request("gpu", "SPOT", 28800)
FLEX = ca.Request("gpu", "FLEX_START", 3600)
SUBNET = "regional/subnetworks/default"
NAT = {
    "name": "shared",
    "sourceSubnetworkIpRangesToNat": "ALL_SUBNETWORKS_ALL_IP_RANGES",
    "natIpAllocateOption": "AUTO_ONLY",
}
GATEWAY = {
    "create": False,
    "subnet": SUBNET,
    "id": "1",
    "router": "preexisting",
    "nat": "shared",
    "managed": False,
}


def shard(zone="asia-east1-a", score=0.9, uptime="3600s"):
    return {
        "scores": {"obtainability": score, "estimatedUptime": uptime},
        "shards": [
            {
                "machineType": "g2-standard-4",
                "provisioningModel": "SPOT",
                "zone": zone,
                "instanceCount": 1,
            }
        ],
    }


def placement(zone):
    return {
        "zone": zone,
        "region": zone[:-2],
        "checked_at": time.time(),
        "network": GATEWAY,
    }


class Simulated:
    def __init__(self):
        self.project = "example-project"
        self.account = "alice@example.invalid"
        self.service_account = "worker@example.invalid"
        self.vm = None
        self.disk = None
        self.attempts = []
        self.failure = None
        self.removals = 0

    def call(self, path, method="GET", body=None, missing=False):
        if method == "POST":
            self.attempts.append(path)
            if self.failure:
                failure, self.failure = self.failure, None
                if isinstance(failure, Exception):
                    raise failure
                return {"name": "op", "error": {"errors": [{"code": failure}]}}
            self.vm = {**body, "id": "12", "lastStartTimestamp": "2026-11-13T12:00:00Z"}
            self.vm["disks"][0]["source"] = "disk_url"
            self.disk = {"name": body["name"], "id": "13", "selfLink": "disk_url"}
            return {"name": "op"}
        if method == "DELETE":
            self.removals += 1
            self.vm = self.disk = None
            return {"name": "delete"}
        if "/instances/" in path:
            return self.vm
        if "/disks/" in path:
            return self.disk
        raise AssertionError(path)

    def wait(self, scope, op, *, queue_seconds=0):
        return op


class VpTests(unittest.TestCase):
    def test_cli_rejects_invalid_requests_before_auth(self):
        cli = Path(__file__).resolve().parents[1] / "vp/cli.py"
        for options in (
            "cpu --flex",
            "cpu --region ../us-east1",
            "cpu --duration 8d",
            "gpu --duration 45m",
            "gpu --duration 8h --spot --wait 10m",
            "gpu --duration 8h --flex --wait 89s",
            "gpu --duration 8h --flex --wait 121m",
            "gpu --duration 8h --spot --standard",
        ):
            with (
                self.subTest(options=options),
                patch.object(sys, "argv", [str(cli), *options.split()]),
                patch.object(sys, "stderr", io.StringIO()),
                patch("vp.config.resolve", return_value=Settings()),
                patch(
                    "vp.cloud.Cloud",
                    side_effect=AssertionError("unexpected auth"),
                ),
                patch("os.umask"),
            ):
                with self.assertRaises(SystemExit) as exit_code:
                    runpy.run_path(str(cli), run_name="__main__")
                self.assertEqual(exit_code.exception.code, 2)

    def test_gpu_machine_inventory_batches_and_rejects_partial_data(self):
        cloud = Mock()
        machine = {
            "name": "g2-standard-4", "zone": "asia-east1-a",
            "accelerators": [{"guestAcceleratorType": "nvidia-l4", "guestAcceleratorCount": 2}],
        }
        cloud.call.side_effect = [
            {"items": {"zones/asia-east1-a": {"machineTypes": [machine]}}, "nextPageToken": "next"},
            {"items": {"zones/asia-east1-b": {"machineTypes": [dict(machine, zone="asia-east1-b")]}}},
        ]
        self.assertEqual(ca.offered_zones(cloud, GPU), {"asia-east1-a", "asia-east1-b"})
        self.assertIn("pageToken=next", cloud.call.call_args.args[0])
        cloud.call.side_effect = None
        for page in (
            {"unreachables": ["zones/asia-east1-a"], "items": {}},
            {"items": {"zones/asia-east1-a": {"warning": {"code": "UNREACHABLE"}}}},
            {"items": {"zones/asia-east1-b": {"machineTypes": [machine]}}},
        ):
            cloud.call.return_value = page
            self.assertIsNone(ca.offered_zones(cloud, GPU))
        cloud.call.side_effect = ApiError(403, "list permission unavailable")
        self.assertIsNone(ca.offered_zones(cloud, GPU))

    def test_broad_previews_share_machine_inventory_and_overlap_advice(self):
        for kind in ("cpu", "gpu"):
            with self.subTest(kind=kind):
                self.check_broad_preview(kind)

    def check_broad_preview(self, kind):
        regions = ("asia-east1", "asia-east2")
        zone = "asia-east1-a"
        req = ca.Request(kind, "SPOT", 3600, forecast=True)
        checks = Barrier(2, timeout=3)
        cloud = Mock(project="example-project")

        def request(path, method="GET", body=None):
            if path.startswith("/aggregated/machineTypes?"):
                machine = {"name": req.machine, "zone": zone}
                return {"items": {"zones/" + zone: {"machineTypes": [machine]}}}
            self.assertEqual(method, "POST")
            self.assertEqual(body["distributionPolicy"]["zones"], [{"zone": "zones/" + zone}])
            checks.wait()
            result = shard(zone)
            result["shards"][0]["machineType"] = req.machine
            return {"recommendations": [result]}

        def network(client, region, policy):
            checks.wait()
            return GATEWAY

        cloud.call.side_effect = request
        with patch.object(ca, "egress", side_effect=network) as route:
            report = ca.plan(cloud, req, regions=regions)
        route.assert_called_once_with(cloud, "asia-east1", req.nat)
        self.assertEqual(cloud.call.call_count, 2)
        row, = report["ranked"]
        self.assertEqual((row["zone"], row["obtainability"]), (zone, 0.9))
        self.assertIn("asia-east2", report["excluded"])

    def test_incomplete_preview_catalog_falls_back_to_zonal_checks(self):
        regions = ("asia-east1", "asia-east2")
        req = ca.Request("cpu", "STANDARD", 3600, forecast=True)
        cloud = Mock(project="example-project")

        def request(path, **kwargs):
            if path.startswith("/aggregated/machineTypes?"):
                return {"items": {}, "unreachables": ["zones/asia-east1-a"]}
            if path.startswith("/regions/"):
                return {"zones": [path.split("/")[-1] + "-a"]}
            self.assertTrue(path.endswith("/machineTypes/" + req.machine))
            return {"name": req.machine}

        cloud.call.side_effect = request
        with patch.object(ca, "egress", return_value=GATEWAY):
            report = ca.plan(cloud, req, regions=regions)
        self.assertEqual([row["region"] for row in report["ranked"]], list(regions))
        self.assertEqual(cloud.call.call_count, 5)
        cloud.call.reset_mock()
        with patch.object(ca, "egress", return_value=GATEWAY):
            ca.plan(cloud, req, regions=regions, offered=set())
        self.assertEqual(cloud.call.call_count, 4)

    def test_parallel_spot_forecast_keeps_per_zone_scores_and_diagnostics(self):
        req = ca.Request("gpu", "SPOT", 3600, forecast=True)
        cloud = Mock(project="example-project")
        zones = ["asia-east1-a", "asia-east1-b", "asia-east1-c"]
        checks = Barrier(3, timeout=3)

        def request(path, method, body):
            self.assertEqual(method, "POST")
            zone = body["distributionPolicy"]["zones"][0]["zone"].removeprefix("zones/")
            checks.wait()
            if zone == zones[0]:
                return {"recommendations": [shard(zones[1]), shard(zone, score=0.6)]}
            raise ApiError(400, "unavailable")

        cloud.call.side_effect = request
        with patch.object(ca, "egress", return_value=GATEWAY):
            report = ca.plan(cloud, req, regions=("asia-east1", "asia-east2"), offered=set(zones))
        self.assertEqual(cloud.call.call_count, 3)
        rows = report["ranked"]
        self.assertEqual([row["zone"] for row in rows], zones)
        self.assertEqual([row["obtainability"] for row in rows], [0.6, None, None])
        self.assertEqual(rows[0]["source"], "asia-east1-b: unavailable\nasia-east1-c: unavailable")

    def test_batched_offer_uses_provider_inventory_and_advice(self):
        cloud = Mock()
        cloud.call.return_value = {
            "status": "UP", "zones": ["zones/asia-east1-a", "zones/asia-east1-b"],
            "quotas": [
                {"metric": key, "limit": 1000, "usage": 0}
                for key in ("CPUS", "NVIDIA_L4_GPUS", "SSD_TOTAL_GB")
            ],
        }
        with (
            patch.object(ca, "egress", return_value=GATEWAY),
            patch.object(ca, "forecast", return_value=([("asia-east1-a", .9, 3600)], "test")) as forecast,
        ):
            result = ca.regional(cloud, GPU, "asia-east1", {"asia-east1-a"})
        self.assertEqual([row["zone"] for row in result], ["asia-east1-a"])
        cloud.call.assert_called_once_with("/regions/asia-east1")
        forecast.assert_called_once_with(cloud, GPU, "asia-east1", ["asia-east1-a"])

    def test_pinned_zone_checks_overlap_and_preserve_the_exact_forecast(self):
        zone = "asia-east1-a"
        req = ca.Request("gpu", "SPOT", 3600, zone=zone, nat="private")
        checks = Barrier(3, timeout=3)
        cloud = Mock(project="example-project")

        def request(path, method="GET", body=None):
            checks.wait()
            if path == "/regions/asia-east1":
                return {"zones": ["zones/" + zone]}
            self.assertEqual(method, "POST")
            self.assertEqual(body["distributionPolicy"]["zones"], [{"zone": "zones/" + zone}])
            return {"recommendations": [shard(zone), shard("asia-east1-b", score=1)]}

        def route(client, region, policy):
            checks.wait()
            self.assertEqual((client, region, policy), (cloud, "asia-east1", "private"))
            return GATEWAY

        cloud.call.side_effect = request
        with patch.object(ca, "egress", side_effect=route):
            row, = ca.plan(cloud, req)["ranked"]
        self.assertEqual(cloud.call.call_count, 2)
        self.assertEqual((row["zone"], row["obtainability"]), (zone, 0.9))
        self.assertEqual(row["network"], GATEWAY)

    def test_pinned_zone_cannot_bypass_region_or_network_denials(self):
        req = ca.Request("cpu", "STANDARD", 3600, zone="asia-east1-a")
        cloud = Mock(project="example-project")
        with patch.object(ca, "egress", side_effect=ApiError(403, "network denied")):
            cloud.call.side_effect = ApiError(403, "region denied")
            with self.assertRaisesRegex(ApiError, "region denied"):
                ca.plan(cloud, req)
            cloud.call.side_effect = None
            cloud.call.return_value = {"zones": ["zones/asia-east1-a"]}
            with self.assertRaisesRegex(ApiError, "network denied"):
                ca.plan(cloud, req)

    def test_spot_short_forecasts_are_advisory(self):
        rows = [
            shard(),
            shard(uptime="3599.999s"),
            shard(score=0),
            shard(score=float("nan")),
            shard(uptime=""),
            shard("us-east4-c"),
        ]
        split = shard()
        split["shards"] *= 2
        self.assertEqual(
            list(
                ca.recommendations(
                    {"recommendations": rows + [split]}, GPU, ["asia-east1-a"]
                )
            ),
            [("asia-east1-a", 0.9, 3600), ("asia-east1-a", 0.9, 3599.999), ("asia-east1-a", 0, 3600)],
        )

    def test_flex_advice_respects_zone_pin(self):
        zone = "asia-east1-a"
        cloud = Mock(project="test")
        cloud.call.return_value = {}
        req = ca.Request("gpu", "FLEX_START", 3600, zone=zone)
        ca.forecast(cloud, req, "asia-east1", [zone])
        policy = cloud.call.call_args.args[2]["distributionPolicy"]
        self.assertEqual(policy["zones"], [{"zone": "zones/" + zone}])

    def test_query_each_spot_zone_and_reject_cross_zone_scores(self):
        zones = ["asia-east1-a", "asia-east1-b", "asia-east1-c"]
        cloud = Mock(project="analysis-project")
        cloud.call.side_effect = [
            {"recommendations": [shard(zones[0])]},
            {"recommendations": [shard(zones[0]), shard(zones[1], uptime="600s")]},
            {"recommendations": [shard(zones[2])]},
        ]
        rows, _ = ca.forecast(cloud, GPU, "asia-east1", zones)
        self.assertEqual([x[0] for x in rows], zones)
        for call in cloud.call.call_args_list:
            self.assertIn(
                "/projects/analysis-project/regions/asia-east1/", call.args[0]
            )
        self.assertEqual(
            [
                c.args[2]["distributionPolicy"]["zones"]
                for c in cloud.call.call_args_list
            ],
            [[{"zone": "zones/" + z}] for z in zones],
        )

    def test_partial_advice_error_retains_other_scores(self):
        c = Mock()
        c.call.side_effect = [
            ApiError(400, "unsupported"),
            {"recommendations": [shard()]},
        ]
        rows, _ = ca.forecast(c, GPU, "asia-east1", ["asia-east1-c", "asia-east1-a"])
        self.assertEqual(rows, [("asia-east1-a", 0.9, 3600.0)])
        c.call.side_effect = ApiError(403, "denied")
        with self.assertRaises(ApiError):
            ca.forecast(c, GPU, "asia-east1", ["asia-east1-a"])

    def test_priority_and_scope(self):
        def recommend(cloud, req, r):
            return [
                dict(
                    placement(r + "-a"),
                    obtainability=0.95 if r == "asia-northeast1" else 0.6,
                    estimated_spot_seconds=3600 if r == "asia-northeast1" else 28800,
                )
            ]

        cloud = Mock(project="example-project", call=Mock(return_value={"quotas": []}))
        cloud.settings.regions = ("us-west4", "asia-northeast1")
        with patch.object(ca, "regional", side_effect=recommend) as query:
            report = ca.plan(cloud, GPU)
            self.assertEqual(report["ranked"][0]["region"], "asia-northeast1")
            self.assertEqual(report["project"], cloud.project)
            self.assertEqual(
                {c.args[2] for c in query.call_args_list}, set(cloud.settings.regions)
            )
            query.reset_mock()
            req = ca.Request("cpu", "STANDARD", 3600, "us-east4")
            report = ca.plan(cloud, req)
            query.assert_called_once_with(cloud, req, "us-east4")
            self.assertEqual(report["ranked"][0]["region"], "us-east4")
            cloud.settings.regions = ()
            query.reset_mock()
            us = {"us-east4", "us-west4", "us-new99"}
            cloud.call.return_value["items"] = [{"name": r} for r in us | {"asia-east1"}]
            ca.plan(cloud, CPU)
            self.assertEqual(
                {call.args[2] for call in query.call_args_list},
                us,
            )
            query.reset_mock()
            worldwide = {"us-west4", "asia-east1", "europe-west4", "africa-south1"}
            cloud.call.return_value["items"] = [{"name": r} for r in worldwide]
            ca.plan(cloud, GPU)
            self.assertEqual({c.args[2] for c in query.call_args_list}, worldwide)

    def test_machine_and_accelerator_pass_through(self):
        for machine, accelerator, count in (
            ("a3-highgpu-8g", None, 1),
            ("g4-standard-48", None, 1),
            ("n1-standard-16", "nvidia-tesla-v100", 4),
            ("future-accelerator-machine", "future-provider-accelerator", 7),
        ):
            req = ca.Request("gpu", "STANDARD", 3600, machine_type=machine,
                             accelerator=accelerator, accelerator_count=count)
            body = leases.insert_body(req, "worker", "lease", "zone", SUBNET,
                                      owner="a" * 32, service_account="worker@example.invalid")
            self.assertEqual(body["machineType"], "zones/zone/machineTypes/" + machine)
            if accelerator:
                self.assertEqual(body["guestAccelerators"], [{
                    "acceleratorType": "zones/zone/acceleratorTypes/" + accelerator,
                    "acceleratorCount": count,
                }])
                regional = leases.regional_body(body, ["zone"], {"zone"})
                self.assertEqual(regional["instanceProperties"]["guestAccelerators"],
                                 [{"acceleratorType": accelerator, "acceleratorCount": count}])
            else:
                self.assertNotIn("guestAccelerators", body)
        self.assertEqual(ca.Request("cpu", "STANDARD", 3600,
                                   machine_type="n2-custom-6-12288").machine, "n2-custom-6-12288")

    def test_no_forecast_does_not_gate_spot(self):
        c = Mock()
        c.call.return_value = {}
        self.assertEqual(ca.forecast(c, GPU, "asia-east1", ["asia-east1-b"])[0], [])
        c.call.side_effect = ApiError(403, "denied")
        with self.assertRaises(ApiError):
            ca.forecast(c, FLEX, "asia-east1", ["asia-east1-b"])
        c.call.side_effect = ApiError(400, "maxRunDuration not specified")
        rows, _ = ca.forecast(c, FLEX, "asia-east1", ["asia-east1-b"])
        self.assertEqual(rows, [("asia-east1-b", None, None)])
        self.assertEqual(
            c.call.call_args.args[2]["instanceProperties"]["scheduling"][
                "maxRunDuration"
            ],
            "3600s",
        )

    def test_quota_is_provider_owned_and_missing_advice_preserves_zones(self):
        cloud = Mock()
        cloud.call.return_value = {
            "zones": ["zones/asia-east1-a", "zones/asia-east1-b"],
            "quotas": [{"metric": "NVIDIA_L4_GPUS", "limit": 0, "usage": 0}],
        }
        with patch.object(ca, "egress", return_value=GATEWAY), patch.object(
            ca, "forecast", side_effect=ApiError(400, "Unsupported shape: exact provider text")
        ):
            ranked = ca.regional(cloud, GPU, "asia-east1", {"asia-east1-a", "asia-east1-b"})
        self.assertEqual([row["zone"] for row in ranked], ["asia-east1-a", "asia-east1-b"])
        self.assertEqual(ranked[0]["source"], "Unsupported shape: exact provider text")
        self.assertIsNone(ranked[0]["obtainability"])

    def test_existing_egress(self):
        self.assertTrue(network.covers(NAT, SUBNET))
        self.assertFalse(network.covers(dict(NAT, type="PRIVATE"), SUBNET))
        self.assertFalse(
            network.covers(dict(NAT, endpointTypes=["ENDPOINT_TYPE_SWG"]), SUBNET)
        )
        specific = dict(
            NAT,
            sourceSubnetworkIpRangesToNat="LIST_OF_SUBNETWORKS",
            subnetworks=[{"name": SUBNET, "sourceIpRangesToNat": ["PRIMARY_IP_RANGE"]}],
        )
        self.assertTrue(network.covers(specific, SUBNET))
        self.assertFalse(network.covers(specific, "other"))
        vpc = "project/global/networks/default"
        c = Mock()
        c.call.side_effect = [
            {"network": vpc, "selfLink": SUBNET},
            {"nextPageToken": "foo"},
            {
                "items": [
                    {"network": vpc, "name": "preexisting", "id": "1", "nats": [NAT]}
                ]
            },
        ]
        self.assertEqual(network.ensure(c, "asia-east1", "existing"), GATEWAY)
        self.assertEqual(len(c.call.call_args_list), 3)

    @patch("vp.network.time.sleep")
    def test_workflow_once_and_reuse(self, sleep):
        c = Mock()
        c.call.side_effect = [{"name": "exec"}, {"state": "ACTIVE"}]
        with patch.object(
            network, "egress", side_effect=[{"create": True}, GATEWAY, GATEWAY]
        ):
            self.assertEqual(network.ensure(c, "us-east4"), GATEWAY)
            self.assertEqual(network.ensure(c, "us-east4"), GATEWAY)
        self.assertEqual(c.call.call_count, 2)
        self.assertEqual(
            json.loads(c.call.call_args_list[0].args[2]["argument"]),
            {"region": "us-east4"},
        )

    def test_scheduling(self):
        for req in [CPU, GPU, FLEX, ca.Request("cpu", "SPOT", 28800)]:
            b = leases.insert_body(
                req,
                "worker",
                "id",
                "zone",
                SUBNET,
                owner="a" * 32,
                service_account="test@example.invalid",
            )
            self.assertEqual(b["serviceAccounts"][0]["email"], "test@example.invalid")
            self.assertNotIn("accessConfigs", b["networkInterfaces"][0])
            self.assertEqual(b["tags"]["items"], [network.SSH_TAG])
            self.assertEqual(b["scheduling"]["provisioningModel"], req.model)
            self.assertEqual(
                int(b["scheduling"]["maxRunDuration"]["seconds"]), req.seconds
            )
            self.assertTrue(b["disks"][0]["autoDelete"])
            self.assertEqual(b["scheduling"]["instanceTerminationAction"], "DELETE")
            self.assertEqual("params" in b, req == FLEX)
            self.assertNotIn("guestAccelerators", b)
            self.assertEqual(any(item["key"] == "install-nvidia-driver" for item in b["metadata"]["items"]), req.kind == "gpu")


class LeaseTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.state = Path(tmp.name)
        for p in [
            patch.object(leases, "STATE", self.state),
            patch.object(network, "ensure", return_value=GATEWAY),
        ]:
            p.start()
            self.addCleanup(p.stop)
        self.cloud = Simulated()
        self.report = {
            "project": self.cloud.project,
            "ranked": [placement("us-east4-a"), placement("us-east4-c")],
            "excluded": {},
        }

    def test_native_gpu_admission_and_provider_error(self):
        req = ca.Request("gpu", "STANDARD", 3600, machine_type="n1-standard-8",
                         accelerator="nvidia-tesla-t4", accelerator_count=2)
        record = leases.admit(self.cloud, req, self.report)
        self.assertEqual(record["machine"], "n1-standard-8")
        self.assertEqual(record["accelerators"], [{"type": "nvidia-tesla-t4", "count": 2}])
        leases.release(self.cloud, record["name"])
        diagnostic = "Quota 'NVIDIA_T4_GPUS' exceeded. Limit: 0.\nRequest ID: abc."
        self.cloud.failure = ApiError(403, diagnostic)
        with self.assertRaises(ApiError) as error:
            leases.admit(self.cloud, req, self.report)
        self.assertEqual(str(error.exception), diagnostic)

    def test_foreign_placement_and_missing_identity_fail_before_network_mutation(self):
        with patch.object(network, "ensure") as setup:
            with self.assertRaisesRegex(RuntimeError, "different project"):
                leases.admit(
                    self.cloud, CPU, dict(self.report, project="another-project")
                )
            self.cloud.service_account = None
            with self.assertRaisesRegex(ValueError, "service account"):
                leases.admit(self.cloud, CPU, self.report)
            setup.assert_not_called()
            self.assertEqual(self.cloud.attempts, [])

    def test_release_rejects_foreign_projects_workloads_and_extra_disks(self):
        record = leases.admit(self.cloud, CPU, self.report)
        self.assertTrue(record["name"].startswith("vp-cpu-"))
        self.assertEqual(self.cloud.vm["labels"]["vp-lease"], record["lease"])
        self.assertEqual(record["project"], self.cloud.project)
        self.assertEqual(
            self.cloud.vm["serviceAccounts"][0]["email"], self.cloud.service_account
        )
        with (
            patch.object(self.cloud, "project", "another-project"),
            patch.object(self.cloud, "call") as request,
        ):
            with self.assertRaisesRegex(RuntimeError, "No local lease"):
                leases.release(self.cloud, record["name"])
            request.assert_not_called()
        for changes in ({"workload": "other"}, {"vp-lease": "different"}):
            with (
                patch.dict(self.cloud.vm["labels"], changes),
                self.assertRaisesRegex(RuntimeError, "identity changed"),
            ):
                leases.release(self.cloud, record["name"])
        self.cloud.vm["disks"].append({"autoDelete": True})
        with self.assertRaisesRegex(RuntimeError, "identity changed"):
            leases.release(self.cloud, record["name"])
        self.assertFalse(self.cloud.removals)

    def test_rejects_unmanaged_names_before_reading_local_state(self):
        for name in ("../other", "cpu", "other-cpu-1-2", "vp-disk-11-22"):
            with self.subTest(name=name), self.assertRaises(ValueError):
                leases.release(self.cloud, name)

    def test_cancel_during_network_setup_prevents_vm_creation(self):
        check = Mock(side_effect=[None, SystemExit(143)])
        with self.assertRaises(SystemExit):
            leases.admit(self.cloud, CPU, self.report, check_cancel=check)
        self.assertFalse(self.cloud.attempts)
        self.assertFalse(list(self.state.iterdir()))

    def test_lease_pins_the_policy_and_records_the_observed_gateway(self):
        req = ca.Request("cpu", "STANDARD", 3600, nat="existing")
        with patch.object(network, "ensure", return_value=GATEWAY) as ensure:
            record = leases.admit(self.cloud, req, self.report)
        self.assertEqual(record["nat"], "existing")
        self.assertEqual(record["attempts"][0]["network"], GATEWAY)
        self.assertEqual(ensure.call_count, 2)
        for call in ensure.call_args_list:
            self.assertEqual(call.args, (self.cloud, "us-east4", "existing"))
        self.assertEqual(leases.release(self.cloud, record["name"])["network"], GATEWAY)

    def test_release_shows_real_polls_without_reissuing_delete(self):
        record = leases.admit(self.cloud, GPU, self.report)
        original = self.cloud.call
        reporter = progress.Reporter("")
        elapsed = 0

        def tick(seconds):
            nonlocal elapsed
            for _ in range(seconds):
                elapsed += 1
                reporter.tick(reporter.started + elapsed)

        def call(path, method="GET", *args, **kwargs):
            if path.endswith("/operations/delete"):
                if elapsed >= 54:
                    return {"status": "DONE"}
                return {"name": "delete", "status": "RUNNING", "progress": 40}
            result = original(path, method, *args, **kwargs)
            if method == "DELETE":
                result["status"] = "PENDING"
            return result

        self.cloud.call = call
        self.cloud.wait = Cloud.wait.__get__(self.cloud)
        with (
            patch.object(progress, "_active", reporter),
            patch("time.sleep", tick),
            patch("sys.stdout", new_callable=io.StringIO) as out,
            patch("sys.stderr", new_callable=io.StringIO) as err,
        ):
            leases.release(self.cloud, record["name"])
        self.assertEqual(self.cloud.removals, 1)
        self.assertEqual(out.getvalue(), "")
        self.assertEqual(
            err.getvalue().splitlines(),
            [
                f"[{t}s] Deleting GPU worker in us-east4-a · running · 40%"
                for t in (5, 30)
            ],
        )

    def test_short_wait_and_failed_command_leave_no_reporter(self):
        with (
            patch("sys.stderr", new_callable=io.StringIO) as err,
            self.assertRaises(TimeoutError),
            progress.reporting("Checking VM"),
        ):
            progress.stage("Waiting for SSH")
            raise TimeoutError
        self.assertEqual(err.getvalue(), "")
        self.assertIsNone(progress._active)

    def test_only_verified_stockout_retries(self):
        self.cloud.failure = "ZONE_RESOURCE_POOL_EXHAUSTED"
        record = leases.admit(self.cloud, CPU, self.report)
        self.assertEqual(record["zone"], "us-east4-c")
        self.assertEqual(len(self.cloud.attempts), 2)
        self.assertEqual(record["deadline"], 1794585600)
        self.assertEqual(
            leases.release(self.cloud, record["name"])["status"], "released"
        )
        leases.release(self.cloud, record["name"])
        self.assertEqual(self.cloud.removals, 1)

    def test_flex_queue_once_after_immediate_attempts(self):
        req = ca.Request("gpu", "FLEX_START", 21600, flex_wait=600)
        self.cloud.failure = "ZONE_RESOURCE_POOL_EXHAUSTED"
        original = self.cloud.call
        waits = []

        def record_wait(path, method="GET", body=None, **kwargs):
            if method == "POST":
                waits.append(body["params"]["requestValidForDuration"]["seconds"])
                if len(waits) == 2:
                    self.cloud.failure = "ZONE_RESOURCE_POOL_EXHAUSTED"
            return original(path, method, body, **kwargs)

        self.cloud.call = record_wait
        record = leases.admit(self.cloud, req, self.report)
        self.assertEqual(waits, ["0", "0", "600"])
        self.assertEqual(record["seconds"], 21600)
        self.assertEqual(record["attempts"][-1]["queue_seconds"], 600)
        self.assertEqual(record["zone"], "us-east4-a")

    def test_no_queue_when_immediately_available(self):
        req = ca.Request("gpu", "FLEX_START", 21600, flex_wait=600)
        record = leases.admit(self.cloud, req, self.report)
        self.assertEqual([a["queue_seconds"] for a in record["attempts"]], [0])

    def test_missing_ownership_ids_cannot_release_an_allocated_vm(self):
        record = leases.admit(self.cloud, CPU, self.report)
        for key in ("disk_id", "id"):
            incomplete = record.copy()
            del incomplete[key]
            leases.save(incomplete)
            with self.assertRaisesRegex(RuntimeError, "identity changed"):
                leases.release(self.cloud, record["name"])
        self.assertFalse(self.cloud.removals)

    def test_replacement_is_protected(self):
        record = leases.admit(self.cloud, CPU, self.report)
        self.cloud.disk["id"] = "replaced"
        with self.assertRaises(RuntimeError):
            leases.release(self.cloud, record["name"])
        self.assertFalse(self.cloud.removals)

    def test_no_retry_on_timeout_or_quota_failure(self):
        for failure in (TimeoutError(), "QUOTA_EXCEEDED"):
            cloud = Simulated()
            cloud.failure = failure
            with self.assertRaises((TimeoutError, RuntimeError)):
                leases.admit(cloud, CPU, self.report)
            self.assertEqual(len(cloud.attempts), 1)
            if isinstance(failure, TimeoutError):
                receipt = json.loads(next(self.state.glob("*/*.json")).read_text())
                self.assertEqual(receipt["status"], "requesting")

    def test_boot_pin_survives_placement_refresh(self):
        self.report["ranked"][0]["checked_at"] = 0
        self.report["runtime"] = {"image_id": "123"}
        refreshed = {"ranked": [placement("us-east4-c")]}
        actual = self.cloud.call

        def provider(*args, **kwargs):
            result = actual(*args, **kwargs)
            if self.cloud.disk:
                self.cloud.disk["sourceImageId"] = observed
            return result

        with (
            patch.object(pricing, "placement", return_value=refreshed),
            patch.object(self.cloud, "call", side_effect=provider),
        ):
            for observed in ("456", None):
                with self.assertRaisesRegex(RuntimeError, "Granted instance differs"):
                    leases.admit(self.cloud, CPU, self.report)
                self.assertIsNone(self.cloud.vm)
            observed = "123"
            record = leases.admit(self.cloud, CPU, self.report)
            self.assertEqual(record["zone"], "us-east4-c")

    def test_stale_advice_is_refreshed(self):
        self.report["ranked"][0]["checked_at"] = 0
        with patch.object(
            pricing, "placement", return_value={"ranked": [placement("us-east4-c")]}
        ) as refresh:
            record = leases.admit(self.cloud, CPU, self.report)
        self.assertEqual(record["zone"], "us-east4-c")
        refresh.assert_called_once()

    def test_queue_budget_survives_nine_rejections(self):
        req = ca.Request("gpu", "FLEX_START", 3600, flex_wait=600)
        ranked = [
            placement(region + "-" + zone)
            for region in ("us-east1", "us-west1", "us-west4")
            for zone in "abc"
        ]
        original = self.cloud.call

        def reject_immediate(path, method="GET", body=None, **kwargs):
            if (
                method == "POST"
                and body["params"]["requestValidForDuration"]["seconds"] == "0"
            ):
                self.cloud.failure = "ZONE_RESOURCE_POOL_EXHAUSTED"
            return original(path, method, body, **kwargs)

        self.cloud.call = reject_immediate
        rec = leases.admit(self.cloud, req, dict(self.report, ranked=ranked))
        self.assertEqual([a["queue_seconds"] for a in rec["attempts"]], [0] * 9 + [600])
        self.assertEqual(rec["zone"], ranked[0]["zone"])

    def test_receipt_uses_scheduled_deletion(self):
        original = self.cloud.call

        def scheduled(*args, **kwargs):
            result = original(*args, **kwargs)
            if self.cloud.vm:
                self.cloud.vm["resourceStatus"] = {
                    "scheduling": {"terminationTimestamp": "2026-11-13T15:59:54Z"}
                }
            return result

        self.cloud.call = scheduled
        rec = leases.admit(self.cloud, CPU, self.report)
        self.assertEqual(rec["deadline"], 1794585594)
