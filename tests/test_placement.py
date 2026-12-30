"""CPU and GPU pricing, local SSH observations and conservative distance estimates."""

import io
import json
import math
import socket
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest.mock import Mock, patch

from vp import cli, latency, locations, pricing, ssh_config
from vp.capacity_advisor import GPU_MACHINE, Request
from vp.config import Settings

EAST = "us-east4"
WEST = "us-west4"
MID = "us-central1"
ORIGIN = ("New York", 40.71, -74.01)


class LocalTimings(unittest.TestCase):
    def setUp(self):
        self.enterContext(patch.object(latency, "shared_estimates", return_value={}))
        self.directory = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(patch.object(latency, "_cache", return_value=self.directory))
        self.origin = self.enterContext(
            patch.object(locations, "origin", return_value=ORIGIN)
        )

    def test_client_origin_expiry_corruption_and_write_failure(self):
        with patch.object(latency.time, "time", return_value=100000):
            latency.record(EAST, [11, 12, 100])
            latency.record(MID, [50], measured=100000 - latency.TTL)
            latency.record(WEST, [20], measured=100001)
            for name, content in [
                ("us-east1", "{"),
                ("us-west1", "null"),
                ("us-west2", "[]"),
            ]:
                (self.directory / (name + ".json")).write_text(content)
            self.assertEqual(latency._recent(ORIGIN), {EAST: 12})
            self.assertFalse(latency._recent(("Chicago", 42, -88)))
            with patch.object(socket, "gethostname", return_value="other-host"):
                self.assertFalse(latency._recent(ORIGIN))
            with patch.object(socket, "gethostname", side_effect=OSError):
                self.assertFalse(latency._recent(ORIGIN))
            with patch.object(Path, "mkdir", side_effect=PermissionError):
                latency.record(EAST, [120])
            self.assertEqual(latency._recent(ORIGIN), {EAST: 12})

    @patch.object(latency.time, "time", return_value=100000)
    def test_weighted_sessions_are_isolated_by_route_and_client(self, clock):
        latency.record(EAST, [39, 40, 500])
        latency.record(EAST, [10], measured=clock() - latency.HALF_LIFE)
        latency.record(MID, [60])
        chicago = ("Chicago", 42, -88)
        self.origin.return_value = chicago
        latency.record(EAST, [70])
        with patch.object(socket, "gethostname", return_value="other-host"):
            latency.record(EAST, [80])
            self.assertEqual(latency._recent(chicago), {EAST: 80})
        self.assertEqual(latency._recent(chicago), {EAST: 70})
        self.assertEqual(latency._recent(ORIGIN), {EAST: 30, MID: 60})
        clock.return_value += latency.TTL - latency.HALF_LIFE
        self.assertEqual(latency._recent(ORIGIN), {EAST: 40, MID: 60})

    @patch.object(latency.time, "time", return_value=100000)
    def test_legacy_history_invalid_entries_and_bounded_retention(self, clock):
        path = self.directory / (EAST + ".json")
        old = {
            "client": socket.gethostname(),
            "origin": ORIGIN,
            "time": clock(),
            "ms": 10,
        }
        path.write_text(json.dumps(old))
        latency.record(EAST, [20])
        self.assertEqual(latency._recent(ORIGIN), {EAST: 15})
        entries = json.loads(path.read_text())
        entries.extend([None, {}, dict(old, ms=True), dict(old, time=clock() + 1)])
        path.write_text(json.dumps(entries))
        latency.record(EAST, [0, -1, math.nan, math.inf, 2001])
        self.assertEqual(latency._recent(ORIGIN), {EAST: 15})
        with patch.object(latency, "MAX_HISTORY", 2):
            latency.record(EAST, [30])
            latency.record(EAST, [50], measured=clock() - 1)
        self.assertEqual(len(json.loads(path.read_text())), 2)
        self.assertEqual(latency._recent(ORIGIN), {EAST: 25})

    def test_shared_estimates_are_distinct_and_local_readings_win(self):
        with patch.object(
            latency, "shared_estimates", return_value={EAST: 55, MID: -1}
        ) as shared:
            rows = [{"region": EAST}, {"region": MID}]
            latency.annotate(rows)
            shared.assert_called_once_with(ORIGIN)
            self.assertEqual(
                rows, [{"region": EAST, "estimated_ssh_rtt_ms": 55}, {"region": MID}]
            )
            latency.record(EAST, [20])
            rows = [{"region": EAST}]
            latency.annotate(rows)
            self.assertEqual(rows, [{"region": EAST, "ssh_rtt_ms": 20}])

    def test_distance_interpolation_and_direct_override(self):
        for region in (EAST, "us-east5", MID, "us-west1"):
            latency.record(
                region, [20 + 0.05 * locations.miles(ORIGIN, locations.REGIONS[region])]
            )
        rows = [
            {"region": region}
            for region in (WEST, "us-south1", "us-west2", "asia-east1")
        ]
        latency.annotate(rows)
        self.assertIn("~", latency.label(rows[0]))
        self.assertAlmostEqual(
            rows[0]["estimated_ssh_rtt_ms"],
            20 + 0.05 * locations.miles(ORIGIN, locations.REGIONS[WEST]),
        )
        self.assertNotIn("ssh_rtt_ms", rows[0])
        self.assertNotIn("latency_fallback", rows[1])
        for row in rows[2:]:
            self.assertEqual(latency.label(row), "")
        latency.record(WEST, [65])
        direct = [{"region": WEST}]
        latency.annotate(direct)
        self.assertEqual(direct, [{"region": WEST, "ssh_rtt_ms": 65}])

    def test_sparse_or_unhelpful_fit_and_interpolation(self):
        self.assertIsNone(latency.fit([(0, 10), (1, 20), (2, 40), (2, 40)]))
        self.assertIsNone(latency.fit([(0, 40), (1, 30), (2, 20), (3, 10)]))
        self.assertIsNone(latency.fit([(0, 10), (1, 60), (2, 5), (3, 40)]))
        for region in (EAST, "us-east5", MID, "us-west2"):
            latency.record(region, [20])
        with patch.object(latency, "fit", return_value=(0.04, 15)):
            rows = [{"region": WEST}]
            latency.annotate(rows)
            self.assertGreater(rows[0]["estimated_ssh_rtt_ms"], 100)
            self.assertNotIn("latency_fallback", rows[0])

    def test_short_or_mismatched_echo_sequence_is_discarded(self):
        command = ["sh", "-c", "echo worker; echo 0; echo 1; echo 2; echo wrong; cat >/dev/null"]
        with patch.object(latency, "record") as record:
            ssh_config._measure(command, "worker", "gpu", WEST + "-a")
            record.assert_not_called()

    def test_real_subprocess_and_wrong_host(self):
        publish = self.enterContext(patch.object(ssh_config.telemetry, "publish"))
        hostname = socket.gethostname().split(".")[0]
        with patch.object(latency, "record") as record:
            ssh_config._measure(["sh", "-c"], hostname, "cpu", WEST + "-a")
            region, samples = record.call_args.args
            self.assertEqual(region, WEST)
            self.assertEqual(len(samples), 5)
            self.assertTrue(all(ms > 0 for ms in samples))
            with self.assertRaisesRegex(RuntimeError, "wrong host"):
                ssh_config._measure(
                    ["sh", "-c"], hostname + "-other", "cpu", WEST + "-a"
                )
            with self.assertRaisesRegex(RuntimeError, "rejected"):
                ssh_config._measure(
                    ["sh", "-c", "echo rejected >&2; exit 1"],
                    hostname,
                    "cpu",
                    WEST + "-a",
                )
            record.assert_called_once()
            publish.assert_called_once_with(region, samples)


class PricedPlacement(unittest.TestCase):
    def setUp(self):
        self.enterContext(patch.object(latency, "shared_estimates", return_value={}))
        self.cloud = Mock(settings=Settings(regions=(EAST, WEST, MID)))
        self.rates = {
            EAST: {"spot": 0.04, "standard": 0.05},
            WEST: {"spot": 0.01, "standard": 0.08},
            MID: {"spot": 0.03, "standard": 0.06},
        }
        self.req = Request("cpu", "SPOT", 14400)
        self.plan = self.enterContext(
            patch.object(pricing, "plan", side_effect=self.recommend)
        )
        self.prices = self.enterContext(
            patch.object(
                pricing,
                "price_list",
                return_value={
                    "prices": {self.req.machine: self.rates, GPU_MACHINE: self.rates},
                    "fetched": 1000,
                },
            )
        )
        self.enterContext(patch.object(locations, "origin", return_value=ORIGIN))
        self.recent = self.enterContext(
            patch.object(latency, "_recent", return_value={})
        )

    def recommend(self, cloud, req, *, regions=None):
        return {
            "machine": req.machine,
            "model": req.model,
            "seconds": req.seconds,
            "project": "test",
            "image": "ubuntu",
            "excluded": {},
            "ranked": [
                {
                    "region": r,
                    "zone": r + "-b",
                    "obtainability": 0.95 if r == EAST else 0.8,
                    "estimated_spot_seconds": 3600,
                    "source": "test",
                    "network": {"create": True},
                }
                for r in regions or (EAST, WEST)
            ],
        }

    def order(self, req=None):
        return [
            row["region"]
            for row in pricing.placement(self.cloud, req or self.req)["ranked"]
        ]

    def test_ready_gateway_breaks_score_ties_only(self):
        from dataclasses import replace

        original = self.plan.side_effect

        def gateway(*args, **kwargs):
            report = original(*args, **kwargs)
            for row in report["ranked"]:
                row["network"]["create"] = row["region"] != EAST
                row["obtainability"] = 0.9
            report["ranked"].reverse()
            return report

        self.plan.side_effect = gateway
        req = replace(Request("gpu", "SPOT", 3600), prefer_ready_network=True)
        self.assertEqual(self.order(req)[0], WEST)
        self.rates[WEST]["spot"] = self.rates[EAST]["spot"]
        self.rates[MID]["spot"] = 0.06
        self.assertEqual(self.order(req)[0], EAST)
        self.assertEqual(set(self.order(req)), {EAST, WEST, MID})
        self.assertEqual(self.order(replace(req, prefer_ready_network=False))[0], WEST)

    def test_explicit_zero_never_receives_the_unknown_forecast(self):
        def advise(cloud, req, *, regions):
            report = self.recommend(cloud, req, regions=regions)
            for row, probability in zip(report["ranked"], (0.25, 0, None), strict=True):
                row["obtainability"] = probability
            return report

        self.plan.side_effect = advise
        self.assertEqual(self.order(), [MID, EAST, WEST])

    def test_price_and_capacity_dominate_latency(self):
        self.recent.return_value = {WEST: 329.5, EAST: 1}
        for kind in ("cpu", "gpu"):
            req = Request(kind, "SPOT", 3600)
            self.rates[WEST]["spot"] = 0.01090
            self.rates[EAST]["spot"] = 0.02518
            self.assertEqual(self.order(req)[0], WEST)
            self.rates[WEST]["spot"] = 0.023
            self.assertEqual(self.order(req)[0], EAST)

    def test_private_subnet_precedes_shared_and_new_gateways(self):
        """Keep fallback zones available when the preferred region sells out."""
        original = self.plan.side_effect

        def gateways(*args, **kwargs):
            report = original(*args, **kwargs)
            for row in report["ranked"]:
                row["obtainability"] = 0.9
                row["network"] = {
                    "private_google_access": row["region"] == EAST,
                    "create": row["region"] == WEST,
                }
            return report

        self.plan.side_effect = gateways
        req = Request("gpu", "SPOT", 3600, nat="auto", prefer_ready_network=True)
        self.assertEqual(self.order(req), [WEST, MID, EAST])
        # A slightly higher compute quote wins when it avoids a dedicated NAT IP.
        self.rates[WEST]["spot"] = 0.029
        self.rates[EAST]["spot"] = 0.0305
        self.assertEqual(self.order(req), [MID, EAST, WEST])
        for region in self.rates:
            self.rates[region]["spot"] = 0.03
        self.assertEqual(self.order(req), [EAST, MID, WEST])

    def test_model_price_first_and_advisor_order_for_ties(self):
        self.assertEqual(self.order(), [WEST, MID, EAST])
        self.assertEqual(
            self.order(Request("cpu", "STANDARD", 3600)), [EAST, MID, WEST]
        )
        self.rates[WEST]["spot"] = self.rates[EAST]["spot"]
        self.assertEqual(self.order(), [MID, EAST, WEST])
        for invalid in (None, 0, -1, math.nan, math.inf, True, "0.01"):
            self.rates[MID]["spot"] = invalid
            self.assertEqual(self.order(), [EAST, WEST, MID])

    def test_threshold_and_unmeasured_regions_match_spot_table_and_preview(self):
        self.recent.return_value = {EAST: 25, WEST: 100}
        self.assertEqual(self.order(), [WEST, MID, EAST])
        self.recent.return_value[WEST] = 100.1
        self.assertEqual(self.order(), [WEST, MID, EAST])
        report = pricing.compare(self.cloud, "cpu")
        self.assertEqual([r["region"] for r in report["ranked"]], self.order())
        self.assertEqual(
            json.loads(json.dumps(report))["ranked"][0]["compute_usd_per_hour"], 0.01
        )
        table = pricing.table(report)
        with redirect_stdout(io.StringIO()) as text:
            cli.show_plan(report)
        for output in (table, text.getvalue()):
            self.assertLess(output.index(MID), output.index(EAST))
            self.assertLess(output.index(WEST), output.index(MID))
            self.assertIn("100.1 ms", output)

    def test_preview_groups_identical_neighbors_without_collapsing_json(self):
        report = pricing.placement(self.cloud, self.req)
        row = report["ranked"][0]
        report["ranked"][1:1] = [
            dict(row, zone=WEST + "-c", checked_at=15),
            dict(row, zone=WEST + "-a", obtainability=0.5),
        ]
        with redirect_stdout(io.StringIO()) as text:
            cli.show_plan(report)
        self.assertIn("1–2  us-west4-{b,c}", text.getvalue())
        self.assertIn("3  us-west4-a", text.getvalue())
        self.assertEqual(text.getvalue().count(" 0.01000"), 2)
        self.assertEqual(len(report["ranked"]), 5)

    def test_pins_include_rates_for_both_worker_types(self):
        self.recent.return_value = {WEST: 180}
        for kind in ("cpu", "gpu"):
            report = pricing.placement(self.cloud, Request(kind, "SPOT", 3600, WEST))
            self.assertEqual(self.plan.call_args.kwargs["regions"], (WEST,))
            self.assertEqual([r["region"] for r in report["ranked"]], [WEST])
            row = report["ranked"][0]
            self.assertEqual(row["compute_usd_per_hour"], 0.01)
            self.assertEqual(row["ssh_rtt_ms"], 180)
            pinned = Request(kind, "SPOT", 3600, zone=WEST + "-b")
            self.assertEqual(pricing.placement(self.cloud, pinned)["ranked"], [row])

    def test_pinned_spot_requests_advice_only_for_selected_zone(self):
        from vp.capacity_advisor import forecast

        zone = WEST + "-a"
        self.cloud.call.return_value = {}
        forecast(self.cloud, Request("cpu", "SPOT", 3600, zone=zone), WEST, [zone])
        self.cloud.call.assert_called_once()
        policy = self.cloud.call.call_args.args[2]["distributionPolicy"]
        self.assertEqual(policy["zones"], [{"zone": "zones/" + zone}])

    def test_gpu_plan_prices_and_groups_without_ssh(self):
        with patch.object(latency, "annotate", wraps=latency.annotate) as annotate:
            for region in self.rates:
                self.rates[region]["flex_start"] = self.rates[region]["standard"] / 2
            for model in ("STANDARD", "FLEX_START"):
                with self.subTest(model=model):
                    report = pricing.placement(self.cloud, Request("gpu", model, 28800))
                    rows = report["ranked"]
                    self.assertEqual([r["region"] for r in rows], [EAST, MID, WEST])
                    for row in rows:
                        self.assertEqual(row["rate_model"], model.lower())
                        self.assertEqual(
                            row["compute_usd_per_hour"],
                            self.rates[row["region"]][model.lower()],
                        )
                    rows.insert(1, dict(rows[0], zone=EAST + "-c", checked_at=42))
                    with redirect_stdout(io.StringIO()) as out:
                        cli.show_plan(report)
                    text = out.getvalue()
                    self.assertIn("1–2  us-east4-{b,c}", text)
                    self.assertEqual(
                        text.count("0.05000" if model == "STANDARD" else "0.02500"), 1
                    )
                    self.assertNotIn("(Standard rate)", text)
                    self.assertIn("Latency", text)
                    self.assertEqual(len(json.loads(json.dumps(report))["ranked"]), 4)
            self.assertEqual(annotate.call_count, 2)

    def test_gpu_spot_table_follows_advisor_for_price_ties(self):
        self.rates[MID]["spot"] = self.rates[EAST]["spot"]
        self.recent.return_value = {WEST: 180}
        req = Request("gpu", "SPOT", 28800)
        report = pricing.compare(self.cloud, "gpu")
        self.assertEqual(self.order(req), [WEST, EAST, MID])
        self.assertEqual([r["region"] for r in report["ranked"]], self.order(req))
        self.assertEqual(report["ranked"][0]["compute_usd_per_hour"], 0.01)
        table = pricing.table(report)
        self.assertLess(table.index(WEST), table.index(EAST))
        self.assertLess(table.index(EAST), table.index(MID))
        self.assertIn("Latency", table)
        self.assertIn("180.0 ms", table)
        self.assertTrue(self.recent.called)

    def test_gpu_missing_rate_and_catalog_failure_preserve_capacity(self):
        self.rates[WEST]["spot"] = math.nan
        req = Request("gpu", "SPOT", 3600)
        report = pricing.placement(self.cloud, req)
        self.assertEqual([r["region"] for r in report["ranked"]], [MID, EAST, WEST])
        self.assertNotIn("compute_usd_per_hour", report["ranked"][-1])
        self.assertIn("No unique Spot quote", report["pricing_error"])
        self.assertIn(WEST, report["pricing_error"])
        self.assertIn("price is unknown", pricing.table(report))
        self.prices.side_effect = OSError("offline")
        report = pricing.placement(self.cloud, req)
        self.assertEqual(report["pricing_error"], "offline")
        self.assertEqual([r["region"] for r in report["ranked"]], [EAST, WEST, MID])
        self.assertFalse(any("compute_usd_per_hour" in r for r in report["ranked"]))

    def test_catalog_failure_keeps_advisor_order(self):
        self.prices.side_effect = OSError("offline")
        self.assertEqual(self.order(), [EAST, WEST, MID])
        self.recent.return_value = {EAST: 150}
        self.assertEqual(self.order(), [EAST, WEST, MID])
        self.assertEqual(
            pricing.placement(self.cloud, self.req)["pricing_error"], "offline"
        )
