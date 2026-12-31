"""Public pricing fixtures and read-only comparison checks."""

import gzip
import json
import runpy
import sys
import tempfile
import unittest
from contextlib import redirect_stdout
from io import StringIO
from pathlib import Path
from threading import Barrier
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
        "category": {
            "usageType": "Preemptible" if "Spot" in title else "OnDemand",
            "resourceGroup": "GPU" if "GPU" in title else "LocalSSD",
        },
        "pricingInfo": [{"pricingExpression": expr}],
    }


def page(*tables):
    """Model the provider's embedded regional pricing tables."""

    def cell(text):
        return [1, 1, None, [None, [None, text]]]

    data = [
        [
            [[[cell(title) for title in headers]]],
            [[[cell(value) for value in row]] for row in rows],
            f"Region ({region})",
            [3],
        ]
        for region, headers, rows in tables
    ]
    return (
        "AF_initDataCallback({key: 'ds:0', hash: '1', data:" + json.dumps(data) + "});"
    )


class PricingTests(unittest.TestCase):
    def test_forecast_inventory_scoped_and_expires(self):
        cloud = Mock(account="alice", project="lab")
        req = pricing.Request("cpu", "SPOT", 3600, forecast=True)
        with (
            tempfile.TemporaryDirectory() as root,
            patch.object(pricing, "CACHE", Path(root) / "prices"),
            patch.object(pricing, "time") as clock,
            patch.object(pricing, "search_regions", return_value=("us-east1",)) as regions,
            patch.object(pricing, "offered_zones", return_value={"us-east1-b"}) as zones,
        ):
            clock.time.return_value = 100
            first = pricing._inventory(cloud, req, None)
            self.assertEqual(first, (("us-east1",), {"us-east1-b"}, 100))
            clock.time.return_value = 101
            self.assertEqual(pricing._inventory(cloud, req, None), first)
            regions.assert_called_once()
            zones.assert_called_once()
            clock.time.return_value += pricing.FRESH_SECONDS
            pricing._inventory(cloud, req, None)
            cloud.account = "bob"
            pricing._inventory(cloud, req, None)
            self.assertEqual(zones.call_count, 3)

    def test_provider_prices_match_machine_region_and_model(self):
        headers = [
            "Machine type",
            "GPU",
            "Current Spot pricing (USD)",
            "Price (USD)",
            "DWS Flex-start price (USD)",
            "1 year CUD",
        ]
        body = page(
            (
                VEGAS,
                headers,
                [
                    [
                        "a3-highgpu-1g",
                        "H100",
                        "$3.50 / 1 hour",
                        "$10 / 1 hour",
                        "$4 / 1 hour",
                        "$1 / 1 hour",
                    ],
                    [
                        "new-accelerator-42",
                        "New GPU",
                        "$9 / 1 hour",
                        "N/A",
                        "$8 / 1 hour",
                        "$1 / 1 hour",
                    ],
                    [
                        "g4-standard-48",
                        "RTX",
                        "$10 / 1 month",
                        "N/A",
                        "-",
                        "$1 / 1 hour",
                    ],
                ],
            ),
            (
                "asia-east1",
                headers,
                [
                    [
                        "a3-highgpu-1g",
                        "H100",
                        "$6 / 1 hour",
                        "$12 / 1 hour",
                        "$5 / 1 hour",
                        "$1 / 1 hour",
                    ]
                ],
            ),
        )
        rates = pricing.published_rates(body)
        self.assertEqual(
            rates["a3-highgpu-1g"][VEGAS],
            {"spot": 3.5, "standard": 10, "flex_start": 4},
        )
        self.assertEqual(rates["a3-highgpu-1g"]["asia-east1"]["spot"], 6)
        self.assertEqual(
            rates["new-accelerator-42"][VEGAS], {"spot": 9, "flex_start": 8}
        )
        self.assertNotIn("g4-standard-48", rates)

    def test_conflicting_published_prices_are_omitted(self):
        headers = ["Machine type", "Price (USD)"]
        rates = pricing.published_rates(
            page(
                (VEGAS, headers, [[CPU, "$1 / 1 hour"], [GPU, "$2 / 1 hour"]]),
                (VEGAS, headers, [[CPU, "$4 / 1 hour"]]),
            )
        )
        self.assertNotIn(CPU, rates)
        self.assertEqual(rates[GPU][VEGAS]["standard"], 2)
        with self.assertRaisesRegex(ValueError, "data unavailable"):
            pricing.published_rates("<html>unavailable</html>")

    def test_catalog_is_paginated_and_unit_checked(self):
        disk = sku("Balanced PD Capacity", 110_000_000, "GiBy.mo")
        disk["description"] = "Balanced PD Capacity in Las Vegas"
        t4 = sku("Nvidia Tesla T4 GPU attached to Spot Preemptible VMs", 90_000_000)
        cloud = Mock()
        cloud.call.side_effect = [
            {"skus": [disk], "nextPageToken": "next"},
            {"skus": [t4, sku("Nvidia L4 GPU", 10, "GiBy.h")]},
        ]
        rates = pricing.component_rates(pricing.catalog(cloud))
        self.assertIn("pageToken=next", cloud.call.call_args.args[0])
        self.assertEqual(rates["pd-balanced"][VEGAS], 0.11)
        self.assertEqual(rates["nvidia-t4"][VEGAS]["spot"], 0.09)
        self.assertNotIn("nvidia-l4", rates)

    def test_attached_gpu_adds_discovered_rate_but_integrated_machine_does_not(self):
        key = pricing.shape_key("n1-standard-8", "nvidia-tesla-t4", 2)
        rates = {"n1-standard-8": {VEGAS: {"spot": 0.1}}, GPU: {VEGAS: {"spot": 0.4}}}
        disk = sku("Balanced PD Capacity", 110_000_000, "GiBy.mo")
        t4 = sku("Nvidia Tesla T4 GPU attached to Spot Preemptible VMs", 90_000_000)
        with (
            tempfile.TemporaryDirectory() as tmp,
            patch.object(pricing, "CACHE", Path(tmp) / "prices"),
            patch.object(pricing, "provider_table", return_value=rates) as tables,
            patch.object(pricing, "catalog", return_value=[disk, t4]) as catalog,
        ):
            needed = {
                (key, VEGAS, "spot"),
                (GPU, VEGAS, "spot"),
                (pricing.shape_key("n1-standard-8", "new-gpu"), VEGAS, "spot"),
            }
            report = pricing.price_list(Mock(), False, needed=needed)["prices"]
            self.assertAlmostEqual(report[key][VEGAS]["spot"], 0.28)
            self.assertEqual(report[GPU][VEGAS]["spot"], 0.4)
            self.assertEqual(report["pd-balanced"][VEGAS], 0.11)
            self.assertNotIn(pricing.shape_key("n1-standard-8", "new-gpu"), report)
            catalog.assert_called_once()
            tables.assert_called_once()

    def test_shared_core_spot_prices_use_bundles_or_fractional_cpus(self):
        micro = sku("Spot Preemptible Micro Instance with burstable CPU", 684_000)
        small = sku("Spot Preemptible Small Instance with 1 VCPU", 2_313_000)
        micro["category"]["resourceGroup"] = "F1Micro"
        small["category"]["resourceGroup"] = "G1Small"
        skus = [micro, small]
        for variant in ("", "Custom "):
            prefix = f"Spot Preemptible E2 {variant}Instance "
            skus.extend(
                [
                    sku(prefix + "Core", 4_000_000),
                    sku(prefix + "Ram", 1_000_000, "GiBy.h"),
                ]
            )
        expected = {
            "f1-micro": 0.000684,
            "g1-small": 0.002313,
            "e2-micro": 0.002,
            "e2-small": 0.004,
            "e2-medium": 0.008,
            "e2-custom-micro-1280": 0.00225,
        }
        memory = {
            "e2-micro": 1024,
            "e2-small": 2048,
            "e2-medium": 4096,
            "e2-custom-micro-1280": 1280,
        }

        def shape(cloud, machine, region):
            return {"guestCpus": 2, "isSharedCpu": True, "memoryMb": memory[machine]}

        with (
            tempfile.TemporaryDirectory() as tmp,
            patch.object(pricing, "CACHE", Path(tmp) / "prices"),
            patch.object(
                pricing,
                "provider_table",
                return_value={
                    "e2-micro": {"us-east1": {"spot": 0.007}},
                },
            ),
            patch.object(pricing, "catalog", return_value=skus),
            patch.object(pricing, "machine_shape", side_effect=shape),
        ):
            needed = {(m, VEGAS, "spot") for m in expected}
            needed.add(("e2-micro", "us-east1", "spot"))
            rates = pricing.price_list(Mock(), False, needed=needed, disk=False)[
                "prices"
            ]
            for machine, price in expected.items():
                self.assertAlmostEqual(rates[machine][VEGAS]["spot"], price)
            self.assertEqual(rates["e2-micro"]["us-east1"]["spot"], 0.007)

    def test_custom_shape_and_unlisted_slice_use_provider_metadata(self):
        machine = "new2-custom-6-12288"
        slice_machine = "new3-maxgpu-4g"
        shapes = {
            machine: {"guestCpus": 6, "memoryMb": 12288},
            slice_machine: {
                "guestCpus": 140,
                "memoryMb": 999424,
                "accelerators": [
                    {
                        "guestAcceleratorType": "newvendor-z300",
                        "guestAcceleratorCount": 4,
                    }
                ],
                "bundledLocalSsds": {"partitionCount": 4},
            },
        }
        skus = [
            sku("New2 Custom Instance Core", 100_000_000),
            sku("New2 Custom Instance Ram", 10_000_000, "GiBy.h"),
            sku("New3 Max Newvendor Z300 (1 gpu slice)", 2_000_000_000),
        ]
        skus[-1]["category"]["resourceGroup"] = "GPU"
        with (
            tempfile.TemporaryDirectory() as tmp,
            patch.object(pricing, "CACHE", Path(tmp) / "prices"),
            patch.object(pricing, "provider_table", return_value={}),
            patch.object(pricing, "catalog", return_value=skus),
            patch.object(
                pricing, "machine_shape", side_effect=lambda c, m, r: shapes[m]
            ) as lookup,
        ):
            needed = {(machine, VEGAS, "standard"), (slice_machine, VEGAS, "standard")}
            rates = pricing.price_list(
                Mock(), False, needed=needed, disk=False, kind="gpu"
            )["prices"]
            self.assertAlmostEqual(rates[machine][VEGAS]["standard"], 0.72)
            self.assertEqual(rates[slice_machine][VEGAS]["standard"], 8)
            self.assertEqual(lookup.call_count, 2)
        components = pricing.component_rates(skus)
        self.assertIsNone(
            pricing.component_quote(
                machine,
                dict(shapes[machine], bundledLocalSsds={"partitionCount": 1}),
                VEGAS,
                "standard",
                components,
            )
        )

    def test_public_tables_overlap_and_keep_spot_precedence(self):
        both = Barrier(2, timeout=3)

        def table(client, url):
            both.wait()
            rates = {"spot": 1} if url == pricing.SPOT else {"standard": 3, "spot": 2}
            return {CPU: {VEGAS: rates}}

        with (
            tempfile.TemporaryDirectory() as tmp,
            patch.object(pricing, "CACHE", Path(tmp) / "prices"),
            patch.object(pricing, "provider_table", side_effect=table) as fetch,
        ):
            needed = {(CPU, VEGAS, model) for model in ("spot", "standard")}
            for _ in range(2):
                result = pricing.price_list(Mock(), False, needed=needed, disk=False, kind="cpu")
                self.assertEqual(result["prices"][CPU][VEGAS], {"spot": 1, "standard": 3})
            self.assertEqual(fetch.call_count, 2)

    def test_complete_spot_table_survives_optional_page_failure(self):
        rates = {"spot": 1, "standard": 3}

        def table(client, url):
            if url != pricing.SPOT:
                raise OSError("optional table unavailable")
            return {CPU: {VEGAS: rates}}

        with (
            tempfile.TemporaryDirectory() as tmp,
            patch.object(pricing, "CACHE", Path(tmp) / "prices"),
            patch.object(pricing, "provider_table", side_effect=table),
        ):
            needed = {(CPU, VEGAS, model) for model in rates}
            result = pricing.price_list(Mock(), True, needed=needed, disk=False, kind="cpu")
            self.assertEqual(result["prices"][CPU][VEGAS], rates)

    def test_public_table_compression_is_optional(self):
        with patch.object(pricing, "urlopen") as send, patch.object(pricing, "published_rates") as parse:
            response = send.return_value.__enter__.return_value
            for encoding, data in [("gzip", gzip.compress(b"page")), ("identity", b"page")]:
                response.headers = {"Content-Encoding": encoding}
                response.read.return_value = data
                pricing.provider_table(Mock(), pricing.SPOT)
                parse.assert_called_with("page")

    def test_only_previews_reuse_day_old_tables_until_expiry(self):
        rates = {CPU: {VEGAS: {"spot": 0.1}}}
        with (
            tempfile.TemporaryDirectory() as tmp,
            patch.object(pricing, "CACHE", Path(tmp) / "prices"),
            patch.object(pricing.time, "time", return_value=100000) as clock,
            patch.object(pricing, "provider_table", return_value=rates) as fetch,
        ):
            args = {"needed": {(CPU, VEGAS, "spot")}, "disk": False}
            first = pricing.price_list(Mock(), False, **args)
            clock.return_value += 86400 - 1
            self.assertEqual(pricing.price_list(Mock(), False, forecast=True, **args), first)
            fetch.assert_called_once()
            clock.return_value += 1
            pricing.price_list(Mock(), False, forecast=True, **args)
            self.assertEqual(fetch.call_count, 2)
            pricing.price_list(Mock(), True, forecast=True, **args)
            self.assertEqual(fetch.call_count, 3)
            clock.return_value += 3600
            pricing.price_list(Mock(), False, **args)
            self.assertEqual(fetch.call_count, 4)

    def test_source_cache_refresh_and_provider_error(self):
        rates = {CPU: {VEGAS: {"spot": 0.1}}, GPU: {VEGAS: {"spot": 0.4}}}
        with (
            tempfile.TemporaryDirectory() as tmp,
            patch.object(pricing, "CACHE", Path(tmp) / "prices"),
            patch.object(pricing.time, "time", return_value=5000) as clock,
            patch.object(pricing, "provider_table", return_value=rates) as tables,
            patch.object(pricing, "catalog", side_effect=AssertionError),
        ):
            client = Mock()
            args = {"needed": {(CPU, VEGAS, "spot")}, "disk": False}
            first = pricing.price_list(client, False, **args)
            self.assertEqual(pricing.price_list(client, False, **args), first)
            pricing.price_list(client, False, needed={(GPU, VEGAS, "spot")}, disk=False)
            tables.assert_called_once()
            clock.return_value += 3600
            pricing.price_list(client, False, **args)
            self.assertEqual(tables.call_count, 2)
            pricing.price_list(client, True, **args)
            self.assertEqual(tables.call_count, 3)
            tables.side_effect = ValueError("Provider message")
            with self.assertRaisesRegex(ValueError, "^Provider message$"):
                pricing.price_list(client, True, **args)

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
            with self.assertRaisesRegex(ApiError, "quota"):
                client.call(pricing.CATALOG)
            send.assert_called_once()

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
                ("gpu", "us", (VEGAS,)),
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
        cloud.call.return_value = {
            "items": [{"name": "asia-east1"}, {"name": "us-west4"}]
        }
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
                    regions[0], "us-west4" if kind == "cpu" else "asia-east1"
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
                return_value={
                    "prices": {"e2-standard-8": {VEGAS: {"spot": 0.0416}}},
                    "fetched": 1000,
                },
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

    def test_nondefault_gpu_and_attached_gpu_use_same_comparison(self):
        cloud = Mock(settings=SETTINGS)
        machine = "new-gpu-7"
        key = pricing.shape_key(machine, "new-hardware", 3)
        with (
            patch.object(pricing, "plan", return_value={"ranked": []}),
            patch.object(
                pricing,
                "price_list",
                return_value={
                    "prices": {key: {VEGAS: {"spot": 7.1, "standard": 8.0}}},
                    "fetched": 1,
                },
            ) as prices,
        ):
            report = pricing.compare(
                cloud,
                "gpu",
                VEGAS,
                machine_type=machine,
                accelerator="new-hardware",
                accelerator_count=3,
            )
            self.assertEqual(
                report["usd_per_hour"][VEGAS], {"spot": 7.1, "standard": 8.0}
            )
            self.assertIn((key, VEGAS, "spot"), prices.call_args.kwargs["needed"])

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
            query.assert_called_once_with(
                cloud.return_value,
                "gpu",
                VEGAS,
                True,
                machine_type=None,
                accelerator=None,
                accelerator_count=None,
            )
            launch.assert_not_called()
            self.assertEqual(output.getvalue().strip(), "{}")

    def test_http_errors_show_only_the_message(self):
        from io import BytesIO

        with patch.object(Cloud, "refresh"):
            client = Cloud(SETTINGS)
        client.token = "test"
        body = json.dumps(
            {"error": {"message": "Permission\n denied", "details": ["extra"]}}
        ).encode()
        for raw, expected in [
            (body, "Permission\n denied"),
            (b"<html>service unavailable</html>", "Forbidden"),
        ]:
            with (
                patch(
                    "urllib.request.urlopen",
                    side_effect=HTTPError(
                        "https://example.invalid", 403, "Forbidden", {}, BytesIO(raw)
                    ),
                ),
                self.assertRaisesRegex(ApiError, f"^{expected}$"),
            ):
                client.call("/regions")
