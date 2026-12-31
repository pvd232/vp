"""Exercise workload quotes and ordering with only local pricing fixtures."""

import unittest
from dataclasses import replace
from unittest.mock import Mock, patch

from vp import costs, pricing
from vp.capacity_advisor import Request
from vp.costs import GIB, Workload

IOWA = "us-central1"
TAIWAN = "asia-east1"


class Costs(unittest.TestCase):
    def test_transfer(self):
        for source, region, rate in (
            ("US-CENTRAL1", IOWA, 0),
            ("US", IOWA, 0.02),
            ("US", TAIWAN, 0.08),
            ("EU", IOWA, 0.05),
            ("ASIA", "asia-southeast2", 0.10),
            ("asia-southeast2", "australia-southeast1", 0.08),
            ("europe-west4", "me-west1", 0.11),
            ("africa-south1", "southamerica-east1", 0.14),
            ("NAM4", "us-east1", 0),
            ("NAM4", "us-west1", 0.02),
            ("EUR4", "europe-west4", 0),
            ("ASIA1", "asia-northeast2", 0),
        ):
            with self.subTest(source=source, region=region):
                self.assertEqual(costs.input_transfer(source, region, GIB), rate)
        self.assertIsNone(costs.input_transfer("unknown", IOWA, GIB))
        self.assertIsNone(costs.input_transfer("US", "unknown", GIB))
        self.assertEqual(costs.input_transfer("unknown", IOWA, 0), 0)

    def test_invalid_metadata(self):
        for options in (
            {"input_bytes": -1},
            {"output_bytes": True},
            {"input_bytes": 2.5},
            {"egress_usd_per_gib": float("nan")},
            {"storage_hours": -1},
            {"workspace_disk_gib": 0},
            {"publisher_seconds": -1},
            {"publisher_nat": 1},
            {"publisher_ipv6": True, "publisher_nat": True},
        ):
            with self.subTest(options=options), self.assertRaises(ValueError):
                replace(Workload("US", 0, handoff=True), **options)
        with self.assertRaises(ValueError):
            Workload("US", 0, publisher_nat=True)

    def quote(self, work, region=IOWA, network=None, seconds=3600, **options):
        req = Request("gpu", "STANDARD", seconds, workload=work, **options)
        row = {
            "region": region,
            "network": network or {"create": True},
            "compute_usd_per_hour": 1,
        }
        costs.estimate(req, row, 0.10, 0.08)
        parts = row["cost_breakdown"]
        self.assertAlmostEqual(
            row["cost_usd"],
            sum(v for k, v in parts.items() if k != "missing" and v is not None),
        )
        return parts

    def test_handoff_separates_worker_nat_and_publisher_ip(self):
        work = Workload(
            "US",
            2 * GIB,
            3 * GIB,
            True,
            publisher_seconds=1800,
            workspace_disk_gib=100,
            storage_hours=2,
            egress_usd_per_gib=0.12,
        )
        parts = self.quote(work, seconds=7200)
        self.assertEqual(parts["compute"], 2)
        self.assertAlmostEqual(parts["disk"], (220 * 2 + 100 * 0.5) * 0.10 / 730)
        self.assertAlmostEqual(parts["storage"], 3 * 0.020 * (168 + 2) / 730)
        self.assertAlmostEqual(parts["input_transfer"], 0.04)
        self.assertAlmostEqual(parts["nat"], 2 * 0.0014)
        self.assertAlmostEqual(parts["ip"], 2.5 * 0.005)
        self.assertAlmostEqual(parts["publisher"], 0.04)
        self.assertAlmostEqual(parts["egress"], 0.36)
        self.assertEqual(parts["missing"], ["publisher_disk"])
        private = self.quote(
            work, network={"create": False, "private_google_access": True}
        )
        self.assertEqual(private["nat"], 0)
        self.assertEqual(private["ip"], 0.0025)
        self.assertEqual(private["egress"], parts["egress"])

    def test_ipv6_submission_has_no_publisher_address_charge(self):
        network = {"create": False, "private_google_access": True}
        work = Workload(
            "US", GIB, GIB, True, publisher_ipv6=True, egress_usd_per_gib=0.12
        )
        for seconds in (None, 1800):
            parts = self.quote(
                replace(work, publisher_seconds=seconds), network=network
            )
            self.assertEqual(parts["ip"], 0)
            self.assertEqual(parts["nat"], 0)
            self.assertNotIn("publisher_ip", parts["missing"])
            self.assertEqual(parts["egress"], 0.12)
            self.assertEqual(parts["publisher"], None if seconds is None else 0.04)

    def test_publisher_nat_new_shared_and_private_worker(self):
        work = Workload(
            "US",
            GIB,
            3 * GIB,
            True,
            publisher_seconds=1800,
            publisher_nat=True,
            egress_usd_per_gib=0.12,
        )
        for network, hours, ip_hours, unknown_ip in (
            ({"create": True}, 1.5, 1.5, False),
            ({"create": False}, 1.5, 0, False),
            ({"create": False, "private_google_access": True}, 0.5, 0, True),
        ):
            with self.subTest(network=network):
                parts = self.quote(work, network=network)
                self.assertAlmostEqual(parts["nat"], hours * 0.0014 + 3 * 0.045)
                self.assertAlmostEqual(parts["ip"], ip_hours * 0.005)
                self.assertEqual("publisher_ip" in parts["missing"], unknown_ip)
                self.assertAlmostEqual(parts["egress"], 0.36)

    def test_publisher_nat_partial_estimates(self):
        work = Workload("US", GIB, GIB, True, publisher_nat=True)
        parts = self.quote(work, network={"create": False})
        self.assertAlmostEqual(parts["nat"], 0.0014 + 0.045)
        self.assertIn("publisher_nat_hours", parts["missing"])
        self.assertNotIn("publisher_ip", parts["missing"])
        self.assertIsNone(parts["egress"])
        self.assertIn("publisher_ip", self.quote(work)["missing"])
        unknown = self.quote(replace(work, output_bytes=None, publisher_seconds=1800))
        self.assertIn("output_bytes", unknown["missing"])
        self.assertAlmostEqual(unknown["nat"], 1.5 * 0.0014)
        empty = self.quote(replace(work, output_bytes=0, publisher_seconds=0))
        self.assertEqual(empty["nat"], 0.0014)
        self.assertEqual(empty["ip"], 0.005)
        self.assertNotIn("publisher_ip", empty["missing"])

    def test_no_implied_publisher_runtime_or_public_rate(self):
        work = Workload("US", GIB, handoff=True)
        parts = self.quote(work, network={"create": False})
        self.assertEqual(parts["ip"], 0)
        self.assertIsNone(parts["publisher"])
        self.assertIsNone(parts["storage"])
        self.assertIsNone(parts["egress"])
        self.assertTrue(
            {"output_bytes", "publisher_seconds", "publisher_ip", "workspace_disk_gib"}
            <= set(parts["missing"])
        )
        declared = self.quote(replace(work, output_bytes=GIB))
        self.assertIn("egress", declared["missing"])
        self.assertIn("storage_hours", declared["missing"])
        self.assertAlmostEqual(declared["storage"], 168 * 0.02 / 730)
        self.assertEqual(declared["ip"], 0.005)
        self.assertEqual(declared["nat"], 0.0014)

    def test_public_routes_and_direct_nat(self):
        work = Workload(IOWA, 0, 1025 * GIB, egress_destination="north-america")
        parts = self.quote(work)
        self.assertAlmostEqual(parts["egress"], 1024 * 0.12 + 0.11)
        self.assertAlmostEqual(parts["nat"], 0.0014 + 1025 * 0.045)
        self.assertAlmostEqual(
            self.quote(work, "asia-northeast3")["egress"], 1025 * 0.19
        )
        self.assertIsNone(
            self.quote(replace(work, egress_destination="unknown"))["egress"]
        )
        self.assertIsNone(self.quote(work, "unknown")["egress"])
        self.assertIsNone(self.quote(work, nat="private")["egress"])
        self.assertEqual(self.quote(replace(work, output_bytes=0))["egress"], 0)

    def test_compute_minimum_and_disk_type(self):
        parts = self.quote(Workload(IOWA, 0, 0), seconds=30)
        self.assertAlmostEqual(parts["compute"], 1 / 60)
        self.assertAlmostEqual(parts["disk"], 0.10 * 120 / 730 / 120)
        self.assertIn(
            "disk",
            self.quote(Workload(IOWA, 0), machine_type="g4-standard-48")["missing"],
        )


class Placement(unittest.TestCase):
    def setUp(self):
        self.rates = {IOWA: 1.0, TAIWAN: 0.90}
        self.cloud = Mock()
        self.rows = [
            {
                "region": region,
                "network": {"create": True},
                "obtainability": 0.8,
                "ssh_rtt_ms": 10,
            }
            for region in self.rates
        ]
        self.enterContext(
            patch.object(
                pricing,
                "plan",
                side_effect=lambda *a, **kw: {"ranked": [r.copy() for r in self.rows]},
            )
        )
        self.enterContext(patch.object(pricing.latency, "annotate"))

    def place(self, req):
        prices = {
            req.machine: {r: {"spot": v} for r, v in self.rates.items()},
            "pd-balanced": {r: 0.10 for r in self.rates},
        }
        with patch.object(
            pricing, "price_list", return_value={"prices": prices, "fetched": 1}
        ) as fetch:
            report = pricing.placement(self.cloud, req, regions=tuple(self.rates))
        self.assertEqual(fetch.call_args.kwargs["disk"], req.workload is not None)
        return report["ranked"]

    def test_cost_changes_cpu_and_gpu_placement_only_when_requested(self):
        for kind in ("cpu", "gpu"):
            req = Request(kind, "SPOT", 3600, nat="auto")
            original = self.place(req)
            self.assertEqual(original[0]["region"], TAIWAN)
            self.assertNotIn("cost_usd", original[0])
            self.assertNotIn("cost_breakdown", original[0])
            data = replace(req, workload=Workload("US", 2251904320))
            local, remote = self.place(data)
            self.assertEqual(local["region"], IOWA)
            self.assertLess(local["cost_usd"], remote["cost_usd"])
            self.assertEqual(
                self.place(replace(data, seconds=7200))[0]["region"], TAIWAN
            )

    def test_latency_is_bounded_and_probability_does_not_change_quote(self):
        req = Request("gpu", "SPOT", 3600, workload=Workload(IOWA, 0, 0))
        self.rows[1]["ssh_rtt_ms"] = 2000
        self.assertEqual(self.place(req)[0]["region"], IOWA)
        self.rates[TAIWAN] = 0.70
        first = self.place(req)[0]
        self.assertEqual(first["region"], TAIWAN)
        self.rows[1]["obtainability"] = 0
        self.rows[0]["obtainability"] = None
        self.assertEqual(self.place(req)[1], first | {"obtainability": 0})

    def test_publisher_uses_standard_quote_and_separate_address(self):
        work = Workload(
            "US",
            0,
            GIB,
            True,
            publisher_seconds=1800,
            workspace_disk_gib=30,
            egress_destination="north-america",
        )
        req = Request("gpu", "SPOT", 3600, workload=work)
        prices = {
            req.machine: {IOWA: {"spot": 1}},
            "e2-standard-2": {IOWA: {"standard": 0.08, "spot": 0.01}},
            "pd-balanced": {IOWA: 0.1},
        }
        with patch.object(
            pricing, "price_list", return_value={"prices": prices, "fetched": 1}
        ) as fetch:
            rows = pricing.placement(self.cloud, req, regions=tuple(self.rates))[
                "ranked"
            ]
        self.assertIn(
            ("e2-standard-2", IOWA, "standard"), fetch.call_args.kwargs["needed"]
        )
        parts = rows[0]["cost_breakdown"]
        self.assertAlmostEqual(parts["publisher"], 0.04)
        self.assertAlmostEqual(parts["ip"], 0.0075)
        self.assertEqual(parts["nat"], 0.0014)
        self.assertAlmostEqual(parts["egress"], 0.12)

    def test_disk_catalog_failure_preserves_machine_quotes(self):
        req = Request("gpu", "SPOT", 3600, workload=Workload("US", GIB, 0))
        tables = {
            req.machine: {
                r: {"spot": v, "standard": v * 2} for r, v in self.rates.items()
            }
        }
        with (
            patch.object(pricing, "read_cache", return_value={}),
            patch.object(pricing, "save_cache"),
            patch.object(pricing, "provider_table", return_value=tables),
            patch.object(
                pricing, "catalog", side_effect=OSError("disk catalog unavailable")
            ),
        ):
            report = pricing.placement(self.cloud, req, regions=tuple(self.rates))
        self.assertIn("disk catalog unavailable", report["pricing_error"])
        for row in report["ranked"]:
            self.assertIn("disk", row["cost_breakdown"]["missing"])
            self.assertEqual(
                row["cost_breakdown"]["compute"], self.rates[row["region"]]
            )
            self.assertIsNotNone(row["cost_usd"])

    def test_missing_compute_last(self):
        self.rates[TAIWAN] = None
        rows = self.place(Request("cpu", "SPOT", 3600, workload=Workload("US", GIB)))
        self.assertIsNone(rows[-1]["cost_usd"])
        self.assertIn("compute", rows[-1]["cost_breakdown"]["missing"])
