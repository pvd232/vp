"""Check preview geography without a network connection or machine-specific zone."""

import io
import json
import os
import unittest
from contextlib import redirect_stdout
from unittest.mock import patch

from vp import cli, locations, pricing

TABLE = """US\t+404251-0740023\tAmerica/New_York\tEastern
AU\t-3352+15113\tAustralia/Sydney
"""


def report(*zones):
    return {
        "machine": "e2-standard-2",
        "project": "demo",
        "image": "ubuntu",
        "model": "SPOT",
        "seconds": 14400,
        "ranked": [
            {
                "region": zone.rsplit("-", 1)[0],
                "zone": zone,
                "obtainability": 0.9,
                "estimated_spot_seconds": 3600,
                "network": {"create": True},
                "source": "zonal capacity advisor",
            }
            for zone in zones
        ],
        "excluded": {},
    }


class PlacementLocations(unittest.TestCase):
    def setUp(self):
        self.enterContext(patch.dict(os.environ, TZ="America/New_York", COLUMNS="120"))
        self.enterContext(patch.object(locations.Path, "read_text", return_value=TABLE))

    def test_zone_city_miles_and_order_are_consistent_across_output_formats(self):
        raw = report("asia-northeast1-a", "us-east4-b", "us-east4-a", "future-east1-a")
        with patch.object(locations.metadata, "read", side_effect=AssertionError):
            result = locations.annotate(raw, worker=False)
        self.assertEqual(
            raw,
            report("asia-northeast1-a", "us-east4-b", "us-east4-a", "future-east1-a"),
        )
        data = json.loads(json.dumps(result))
        self.assertEqual(
            data["distance_origin"], {"city": "New York", "source": "time_zone"}
        )
        rows = data["ranked"]
        self.assertEqual([r["zone"] for r in rows], [r["zone"] for r in raw["ranked"]])
        self.assertEqual(rows[0]["city"], "Tokyo")
        self.assertTrue(6700 < rows[0]["distance_miles"] < 6800)
        self.assertEqual(rows[1]["distance_miles"], 217)
        self.assertEqual(rows[2]["distance_miles"], 217)
        self.assertEqual(rows[3], raw["ranked"][3])
        with redirect_stdout(io.StringIO()) as out:
            cli.show_plan(result)
        self.assertIn("distance from New York (time zone)", out.getvalue())
        self.assertRegex(out.getvalue(), r"us-east4-b +Ashburn, VA +~217 mi +— +— +— +90% +1h")
        self.assertRegex(out.getvalue(), r"Obtainable +Forecast")
        self.assertEqual(out.getvalue().count("temporary Cloud NAT"), 1)
        self.assertIn("outbound internet access", out.getvalue())
        result["usd_per_hour"] = {"us-east4": {"spot": 0.01, "standard": 0.04}}
        table = pricing.table(result)
        self.assertRegex(table, r"us-east4 +Ashburn, VA +~217 mi")
        self.assertIn("Latency", table)
        self.assertIn("b 90%", table)
        self.assertIn("75%", table)

    def test_utc_unknown_or_missing_zone_data_still_shows_city(self):
        for zone in ("UTC", "Etc/UTC", "Unknown/Here", ""):
            with self.subTest(zone=zone), patch.dict(os.environ, TZ=zone):
                result = locations.annotate(report("asia-east1-a"), worker=False)
                self.assertNotIn("distance_origin", result)
                self.assertEqual(
                    locations.label(result["ranked"][0]), "Changhua County, Taiwan"
                )
        with patch.object(locations.Path, "read_text", side_effect=FileNotFoundError):
            result = locations.annotate(report("us-east4-b"), worker=False)
            self.assertNotIn("distance_miles", result["ranked"][0])
        self.assertEqual(locations.annotate(report(), worker=False), report())

    def test_worker_uses_its_region_and_handles_missing_metadata(self):
        with patch.object(
            locations.metadata,
            "read",
            return_value=("projects/42/zones/us-west4-b", None),
        ) as read:
            result = locations.annotate(report("us-west4-c", "us-east4-a"), worker=True)
            read.assert_called_once_with("instance/zone")
        self.assertEqual(
            result["distance_origin"], {"city": "Las Vegas, NV", "source": "worker"}
        )
        self.assertEqual(result["ranked"][0]["distance_miles"], 0)
        self.assertIn("~0 mi", locations.label(result["ranked"][0]))
        with patch.object(locations.metadata, "read", side_effect=TimeoutError):
            result = locations.annotate(report("us-east4-a"), worker=True)
            self.assertNotIn("distance_origin", result)

    def test_short_coordinates_and_international_date_line(self):
        _, lat, lon = locations._point("Australia/Sydney", TABLE)
        self.assertAlmostEqual(lat, -33 - 52 / 60)
        self.assertAlmostEqual(lon, 151 + 13 / 60)
        self.assertEqual(locations.miles(("a", 0, 179), ("b", 0, -179)), 138)
        self.assertIsNone(
            locations._point("America/New_York", "US\tbad\tAmerica/New_York")
        )

    def test_narrow_preview_keeps_location_beside_zone(self):
        result = locations.annotate(report("us-east4-a"), worker=False)
        with (
            patch.dict(os.environ, COLUMNS="80"),
            redirect_stdout(io.StringIO()) as out,
        ):
            cli.show_plan(result)
        self.assertRegex(out.getvalue(), r"us-east4-a +Ashburn, VA +~217 mi +— +— +— +90% +1h")

    def test_narrow_spot_comparison_wraps_long_zone_lists(self):
        data = report("us-east4-a", "us-east4-b", "us-east4-c", "us-east4-d")
        data["usd_per_hour"] = {"us-east4": {"spot": 0.01, "standard": 0.04}}
        with patch.dict(os.environ, COLUMNS="42"):
            rows = pricing.table(data).splitlines()[2:]
        self.assertLessEqual(max(map(len, rows)), 42)
        self.assertRegex(rows[0], r"^Region +us-east4$")
        self.assertIn("d 90%", " ".join(" ".join(rows).split()))

    def test_unobserved_columns_stay_in_cpu_and_gpu_plans(self):
        data = report("us-east4-a")
        data["ranked"][0].update(obtainability=None, estimated_spot_seconds=None)
        for machine, model in (("e2-standard-8", "STANDARD"), ("a3-highgpu-1g", "FLEX_START")):
            with self.subTest(machine=machine):
                data.update(machine=machine, model=model)
                header, row = cli.plan_table(data)
                self.assertEqual(
                    header.split(),
                    ["Rank", "Zones", "City", "Distance", "Latency", "USD/h", "Cost", "Obtainable", "Forecast", "NAT"],
                )
                self.assertEqual(row.split(), ["1", "us-east4-a", *["—"] * 7, "New"])

    def test_cost_uses_unrounded_rate_and_fractional_hours(self):
        data = report("us-east4-a")
        data["seconds"] = 5400
        data["ranked"][0]["compute_usd_per_hour"] = 0.123456
        self.assertRegex(cli.plan_table(data)[1], r"0\.12346 +\$0\.18518")

    def test_clock_and_missing_observations_align_in_every_row(self):
        data = locations.annotate(
            report("us-west4-a", "us-east4-b", "us-central1-a"), worker=False
        )
        rows = data["ranked"]
        rows[0].update(ssh_rtt_ms=82.3, compute_usd_per_hour=0.00988)
        rows[1].update(compute_usd_per_hour=0.04505)
        rows[2].update(ssh_rtt_ms=42.6, network={"create": False, "managed": True})
        original = json.dumps(data)
        for width in (120, 80, 42):
            with (
                patch.dict(os.environ, COLUMNS=str(width)),
                redirect_stdout(io.StringIO()) as out,
            ):
                cli.show_plan(data)
            text = out.getvalue()
            self.assertEqual(original, json.dumps(data))
            self.assertNotIn("01:00:00", text)
            body = (
                text.split("Ranked zones", 1)[1].split("\n", 1)[1].split("\n\n", 1)[0]
            )
            if width == 120:
                self.assertLessEqual(max(map(len, body.splitlines())), width)
            header, first, second, third = body.splitlines()
            for label, values in (
                ("USD/h", ["0.00988", "0.04505", "—"]),
                ("Cost", ["$0.03952", "$0.18020", "—"]),
                ("Latency", ["82.3 ms", "—", "42.6 ms"]),
                ("Obtainable", ["90%"] * 3),
                ("Forecast", ["1h"] * 3),
            ):
                end = header.index(label) + len(label)
                for line, value in zip((first, second, third), values, strict=True):
                    self.assertEqual(line[end - len(value) : end], value)
            self.assertEqual(text.count("New means"), 1)
            self.assertEqual(text.count("Shared means"), 1)
        self.assertEqual(pricing.compact_time(5415), "1h 30m 15s")
        self.assertEqual(pricing.compact_time(0), "0s")
