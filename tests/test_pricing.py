"""Public pricing fixtures and read-only comparison checks."""

import json
import runpy
import sys
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from io import StringIO
from pathlib import Path
from unittest.mock import Mock, patch
from urllib.error import HTTPError

from vp import pricing
from vp.cloud import ApiError, Cloud
from vp.config import Settings

SETTINGS = Settings(
    project="example-project",
    account="alice@example.invalid",
    regions=("europe-west4", "us-west4"),
)
VEGAS = "us-west4"
CPU = "e2-standard-2"
GPU = "g2-standard-4"


def sku(title, nanos, unit="h"):
    price = {"currencyCode": "USD", "nanos": nanos}
    expr = {"usageUnit": unit, "tieredRates": [{"unitPrice": price}]}
    return {
        "description": title + " running in Las Vegas",
        "serviceRegions": [VEGAS],
        "category": {"usageType": "Preemptible" if "Spot" in title else "OnDemand"},
        "pricingInfo": [{"pricingExpression": expr}],
    }


CORE = sku("Spot Preemptible E2 Instance Core", 3_380_000)
RAM = sku("Spot Preemptible E2 Instance Ram", 455_000, "GiBy.h")


class PricingTests(unittest.TestCase):
    def test_e2_shape_and_custom_excluded(self):
        data = pricing.totals(
            [
                CORE,
                RAM,
                sku("E2 Instance Core", 24_567_450),
                sku("E2 Instance Ram", 3_291_990, "GiBy.h"),
                sku("Spot Preemptible E2 Custom Instance Core", 3_540_000),
            ]
        )
        self.assertEqual(data[CPU][VEGAS], {"spot": 0.0104, "standard": 0.07547082})
        self.assertEqual(data["e2-standard-8"][VEGAS]["spot"], 0.0416)

    def test_balanced_disk_monthly_price(self):
        disk = sku("Balanced PD Capacity", 110_000_000, "GiBy.mo")
        disk["description"] = "Balanced PD Capacity in Las Vegas"
        self.assertEqual(pricing.totals([disk])["pd-balanced"][VEGAS], 0.11)

    def test_g2_requires_l4(self):
        host = [
            sku("Spot Preemptible G2 Instance Core", 16_840_000),
            sku("Spot Preemptible G2 Instance Ram", 1_973_000, "GiBy.h"),
        ]
        self.assertFalse(pricing.totals(host)[GPU])
        l4 = sku("Nvidia L4 GPU attached to Spot Preemptible VMs", 377_600_000)
        self.assertEqual(pricing.totals([*host, l4])[GPU][VEGAS], {"spot": 0.476528})

    def test_uncertain_rates_are_omitted(self):
        for rows in (
            [CORE],
            [CORE, RAM, sku("Spot Preemptible E2 Instance Core", 1)],
            [CORE, sku("Spot Preemptible E2 Instance Ram", 3)],
        ):
            self.assertFalse(pricing.totals(rows)[CPU])

    def test_pages_cache_expiry_and_refresh(self):
        cloud = Mock()
        cloud.call.side_effect = [
            {"skus": [CORE], "nextPageToken": "next"},
            {"skus": [RAM]},
        ] * 3
        with (
            tempfile.TemporaryDirectory() as d,
            patch.object(pricing, "CACHE", Path(d) / "rates"),
            patch.object(pricing.time, "time", return_value=5000) as clock,
        ):
            data = pricing.price_list(cloud, False)
            self.assertIn("pageToken=next", cloud.call.call_args.args[0])
            self.assertEqual(data["prices"][CPU][VEGAS]["spot"], 0.0104)
            self.assertEqual(pricing.price_list(cloud, False), data)
            self.assertEqual(cloud.call.call_count, 2)
            pricing.price_list(cloud, True)
            self.assertEqual(cloud.call.call_count, 4)
            clock.return_value += 3600
            pricing.price_list(cloud, False)
            self.assertEqual(cloud.call.call_count, 6)

    def test_billing_quota_project_and_no_retry_storm(self):
        with patch.object(Cloud, "refresh"):
            client = Cloud(SETTINGS)
        client.token = "test"
        for account, url, expected in (
            (SETTINGS.account, pricing.CATALOG, SETTINGS.project),
            (SETTINGS.service_account, pricing.CATALOG, None),
            (SETTINGS.account, "/zones", None),
        ):
            client.account = account
            with (
                self.subTest(account=account, url=url),
                patch("urllib.request.urlopen") as send,
            ):
                send.return_value.__enter__.return_value.read.return_value = b"{}"
                client.call(url)
                request = send.call_args.args[0]
                self.assertEqual(request.get_header("X-goog-user-project"), expected)
        with patch(
            "urllib.request.urlopen",
            side_effect=HTTPError(pricing.CATALOG, 429, "quota", {}, None),
        ) as send:
            with self.assertRaisesRegex(ApiError, "rate limit"):
                client.call(pricing.CATALOG)
            send.assert_called_once()

    def test_rate_limit_fallback_and_freshness(self):
        cloud = Mock()
        cloud.call.side_effect = ApiError(429, '{"error": "raw body"}')
        cached = {"fetched": 3600, "prices": pricing.totals([CORE, RAM])}
        with (
            tempfile.TemporaryDirectory() as d,
            patch.object(pricing, "CACHE", Path(d) / "rates"),
            patch.object(pricing.time, "time", return_value=10800) as clock,
            redirect_stderr(StringIO()) as warnings,
        ):
            for invalid in ("", "{}", "broken"):
                pricing.CACHE.write_text(invalid)
                with self.assertRaisesRegex(
                    RuntimeError,
                    "^Cloud Billing rate limit reached. Try again in a minute.$",
                ):
                    pricing.price_list(cloud, False)
            pricing.CACHE.write_text(json.dumps(cached))
            self.assertEqual(pricing.price_list(cloud, False), cached)
            self.assertIn("1970-01-01 01:00 UTC", warnings.getvalue())
            self.assertNotIn("raw body", warnings.getvalue())
            self.assertEqual(json.loads(pricing.CACHE.read_text()), cached)
            with self.assertRaisesRegex(RuntimeError, "rate limit"):
                pricing.price_list(cloud, True)
            clock.return_value = cached["fetched"] + 86400
            with self.assertRaisesRegex(RuntimeError, "rate limit"):
                pricing.price_list(cloud, False)
            clock.return_value = 10800
            cloud.call.side_effect = ApiError(403, "permission denied")
            with self.assertRaisesRegex(ApiError, "permission denied"):
                pricing.price_list(cloud, False)

    def test_only_requested_rates_and_one_shared_disk(self):
        components = {
            "9F88-D0B8-615D": ("h", 3210000),
            "0A84-E9CF-5229": ("GiBy.h", 432000),
            "E7D9-CF86-B013": ("h", 16840000),
            "22F3-4DB2-9B5C": ("GiBy.h", 1973000),
            "25E8-AAEC-A70B": ("h", 377600000),
            "4701-2C6F-375F": ("GiBy.mo", 110000000),
        }

        def get(url):
            self.assertIn("/v2beta/skus/", url)
            unit, nanos = components[url.split("/")[-2]]
            return {
                "skuPrices": [
                    {"consumptionModelDescription": "Commitment"},
                    {
                        "consumptionModelDescription": "Default",
                        "rate": {
                            "tiers": [
                                {
                                    "startAmount": {"value": "0"},
                                    "listPrice": {
                                        "currencyCode": "USD",
                                        "nanos": nanos,
                                    },
                                }
                            ],
                            "unitInfo": {"unit": unit, "unitQuantity": {"value": "1"}},
                        },
                    },
                ]
            }

        cloud = Mock()
        cloud.call.side_effect = get
        with (
            tempfile.TemporaryDirectory() as d,
            patch.object(pricing, "CACHE", Path(d) / "all.json"),
        ):
            cpu = (CPU, VEGAS, "spot")
            gpu = (GPU, VEGAS, "spot")
            report = pricing.price_list(cloud, False, needed={cpu, gpu})
            self.assertEqual(report["prices"][CPU][VEGAS]["spot"], 0.009876)
            self.assertEqual(report["prices"][GPU][VEGAS]["spot"], 0.476528)
            self.assertEqual(report["prices"]["pd-balanced"][VEGAS], 0.11)
            self.assertFalse(pricing.CACHE.exists())
            subset = pricing.price_list(cloud, False, needed={cpu})
            self.assertEqual(subset["prices"][CPU], report["prices"][CPU])
            self.assertEqual(subset["fetched"], report["fetched"])
            self.assertEqual(cloud.call.call_count, 6)

    def test_missing_sku_uses_catalog_but_quota_does_not_trigger_a_scan(self):
        cloud = Mock()
        with (
            tempfile.TemporaryDirectory() as d,
            patch.object(pricing, "CACHE", Path(d) / "all.json"),
            patch.object(pricing, "catalog", return_value=[CORE, RAM]) as full,
        ):
            cloud.call.side_effect = ApiError(429, "quota")
            with self.assertRaisesRegex(RuntimeError, "rate limit"):
                pricing.price_list(cloud, False, needed={(CPU, VEGAS, "spot")})
            full.assert_not_called()
            cloud.call.side_effect = ApiError(404, "retired")
            self.assertEqual(
                pricing.price_list(cloud, False, needed={(CPU, VEGAS, "spot")})[
                    "prices"
                ][CPU][VEGAS]["spot"],
                0.0104,
            )
            full.assert_called_once()

    def test_query_reruns_advisor_even_if_prices_unavailable(self):
        cloud = Mock()
        cloud.settings = SETTINGS
        cloud.call.return_value = {"items": [{"name": VEGAS}, {"name": "asia-east1"}]}
        with (
            patch.object(
                pricing,
                "plan",
                return_value={
                    "machine": CPU,
                    "ranked": [],
                    "excluded": {VEGAS: "Quota"},
                },
            ) as plan,
            patch.object(pricing, "price_list", side_effect=OSError("offline")),
        ):
            for kind, region, expected in [
                ("cpu", None, SETTINGS.regions),
                ("gpu", "us", [VEGAS]),
                ("gpu", None, SETTINGS.regions),
                ("gpu", VEGAS, (VEGAS,)),
            ]:
                report = pricing.compare(cloud, kind, region)
                self.assertEqual(plan.call_args.kwargs["regions"], expected)
                self.assertIn("offline", report["pricing_error"])
            self.assertEqual(plan.call_count, 4)
            self.assertIn("Quota", pricing.table(report))

    def test_spot_comparison_uses_placement_defaults(self):
        cloud = Mock(settings=Settings())
        cloud.call.return_value = {"items": [{"name":"asia-east1"},{"name":"us-west4"}]}
        with (
            patch.object(
                pricing, "plan", side_effect=lambda *args, **kwargs: {}
            ) as plan,
            patch.object(pricing, "price_list", side_effect=OSError("offline")),
        ):
            for kind in ("cpu", "gpu"):
                report = pricing.compare(cloud, kind)
                regions = plan.call_args.kwargs["regions"]
                self.assertEqual(tuple(report["usd_per_hour"]), tuple(regions))
                self.assertEqual(
                    regions[0], "us-east4" if kind == "cpu" else "asia-east1"
                )

    def test_spot_comparison_uses_configured_shape_and_egress(self):
        settings = Settings(
            cpu={"machine": "e2-standard-8"}, nat="existing", regions=(VEGAS,)
        )
        cloud = Mock(settings=settings)
        with (
            patch.object(pricing, "plan", return_value={}) as plan,
            patch.object(
                pricing,
                "price_list",
                return_value={"prices": pricing.totals([CORE, RAM]), "fetched": 1000},
            ) as prices,
        ):
            report = pricing.compare(cloud, "cpu")
            self.assertEqual(report["usd_per_hour"][VEGAS]["spot"], 0.0416)
            self.assertEqual(plan.call_args.args[1].nat, "existing")
            self.assertEqual(plan.call_args.args[1].machine, "e2-standard-8")
            self.assertIn(
                ("e2-standard-8", VEGAS, "spot"), prices.call_args.kwargs["needed"]
            )
            pricing.compare(cloud, "cpu", machine_type="e2-standard-4")
            self.assertEqual(plan.call_args.args[1].machine, "e2-standard-4")

    def test_cli_returns_before_allocation(self):
        cli = Path(__file__).resolve().parents[1] / "vp/cli.py"
        with (
            patch.object(
                sys,
                "argv",
                [str(cli), "spot", "gpu", "--region", VEGAS, "--refresh", "--json"],
            ),
            patch("vp.config.resolve", return_value=SETTINGS),
            patch("os.umask"),
            patch("vp.cloud.Cloud") as cloud,
            patch.object(pricing, "compare", return_value={}) as query,
            patch("vp.leases.admit") as launch,
            redirect_stdout(StringIO()) as output,
        ):
            runpy.run_path(str(cli), run_name="__main__")
            query.assert_called_once_with(cloud.return_value, "gpu", VEGAS, True)
            launch.assert_not_called()
            self.assertEqual(output.getvalue().strip(), "{}")

    def test_alternating_workers_share_cache_without_extending_expiry(self):
        cpu = (CPU, VEGAS, "spot")
        gpu = (GPU, "asia-east1", "spot")
        with (
            tempfile.TemporaryDirectory() as tmp,
            patch.object(pricing, "CACHE", Path(tmp) / "all.json"),
            patch.object(pricing.time, "time", return_value=5000) as now,
            patch.object(pricing, "sku_price", return_value=10000) as lookup,
            patch.object(pricing, "catalog", side_effect=AssertionError),
        ):
            client = Mock()
            pricing.price_list(client, False, needed={cpu})
            now.return_value += 200
            pricing.price_list(client, False, needed={gpu})
            report = pricing.price_list(client, False, needed={cpu, gpu})
            self.assertEqual(lookup.call_count, 7)
            self.assertEqual(report["fetched"], 5000)
            now.return_value = 8600
            pricing.price_list(client, False, needed={cpu, gpu})
            self.assertEqual(lookup.call_count, 10)
            now.return_value += 3600
            lookup.side_effect = ApiError(429, "quota")
            with redirect_stderr(StringIO()) as warnings:
                pricing.price_list(client, False, needed={cpu})
            self.assertIn("Using cached prices", warnings.getvalue())
            with self.assertRaisesRegex(RuntimeError, "rate limit"):
                pricing.price_list(client, True, needed={cpu})

    def test_one_region_comparison_uses_only_compute_components(self):
        with (
            tempfile.TemporaryDirectory() as tmp,
            patch.object(pricing, "CACHE", Path(tmp) / "all.json"),
            patch.object(pricing, "sku_price", return_value=10000) as lookup,
            patch.object(pricing, "plan", side_effect=lambda *a, **kw: {}),
            patch.object(pricing, "catalog", side_effect=AssertionError),
        ):
            for machine, expected in (("cpu", 4), ("gpu", 6)):
                lookup.reset_mock()
                for refresh, count in [
                    (False, expected),
                    (False, expected),
                    (True, 2 * expected),
                ]:
                    report = pricing.compare(
                        Mock(settings=SETTINGS), machine, VEGAS, refresh
                    )
                    self.assertEqual(
                        set(report["usd_per_hour"][VEGAS]), {"spot", "standard"}
                    )
                    self.assertEqual(lookup.call_count, count)
                self.assertTrue(
                    all(c.args[1][1] != "GiBy.mo" for c in lookup.call_args_list)
                )

    def test_http_errors_show_only_the_message(self):
        from io import BytesIO

        with patch.object(Cloud, "refresh"):
            client = Cloud(SETTINGS)
        client.token = "test"
        body = json.dumps(
            {"error": {"message": "Permission\n denied", "details": ["extra"]}}
        ).encode()
        for raw, expected in [
            (body, "Permission denied"),
            (b"<html>service unavailable</html>", "Forbidden"),
        ]:
            with (
                patch(
                    "urllib.request.urlopen",
                    side_effect=HTTPError(
                        "https://example.invalid", 403, "Forbidden", {}, BytesIO(raw)
                    ),
                ),
                self.assertRaisesRegex(ApiError, f"^Google API 403: {expected}$"),
            ):
                client.call("/regions")

    def test_refresh_beats_an_older_catalog(self):
        with (
            tempfile.TemporaryDirectory() as tmp,
            patch.object(pricing, "CACHE", Path(tmp) / "rates"),
            patch.object(pricing.time, "time", return_value=5000) as now,
            patch.object(pricing, "catalog", return_value=[CORE, RAM]) as catalog,
            patch.object(pricing, "sku_price", return_value=10000) as lookup,
        ):
            pricing.price_list(Mock(), False)
            args = {"needed": {(CPU, VEGAS, "spot")}, "disk": False}
            self.assertEqual(pricing.price_list(Mock(), False, **args)["fetched"], 5000)
            lookup.assert_not_called()
            now.return_value = 5050
            pricing.price_list(Mock(), True, **args)
            self.assertEqual(pricing.price_list(Mock(), False, **args)["fetched"], 5050)
            self.assertEqual(lookup.call_count, 2)
            catalog.assert_called_once()
