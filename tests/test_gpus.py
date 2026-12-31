"""Regional GPU catalog tests with no cloud access."""

import io
import json
import unittest
from contextlib import redirect_stdout
from unittest.mock import Mock

from vp import gpus
from vp.capacity_advisor import hardware


class Selection(unittest.TestCase):
    def setUp(self):
        self.cloud = Mock()
        self.cloud.settings.regions = ("us-east1",)
        self.gpu = "nvidia-next"
        def shape(zone, cores, count):
            return {
                "zone": zone, "name": f"g9-standard-{cores}", "guestCpus": cores,
                "accelerators": [{"guestAcceleratorType": self.gpu, "guestAcceleratorCount": count}],
            }
        self.cloud.call.return_value = {"items": {
            "zones/us-east1-a": {"machineTypes": [
                shape("us-east1-a", 32, 2), shape("us-east1-a", 16, 1),
                shape("us-east1-a", 8, 1),
            ]},
            "zones/us-west1-b": {"machineTypes": [shape("us-west1-b", 4, 1)]},
        }}

    def test_location_size_count_and_explicit_machine(self):
        for machine, count, zone, expected in (
            (None, None, None, "g9-standard-8"),
            (None, 2, None, "g9-standard-32"),
            ("g9-standard-16", None, None, "g9-standard-16"),
            (None, 1, "us-west1-b", "g9-standard-4"),
        ):
            result = hardware(self.cloud, {}, machine, self.gpu, count, None, zone)
            self.assertEqual(result, (expected, None, 1))

    def test_no_silent_fallback(self):
        for machine, gpu, count in (
            ("e2-standard-4", self.gpu, 1), (None, self.gpu, 3),
            (None, "unknown", 1), (None, self.gpu, 0),
            ("g2-standard-4", "nvidia-tesla-t4", 1),
        ):
            with self.assertRaises(ValueError):
                hardware(self.cloud, {}, machine, gpu, count, None)

    def test_attached_gpu_overrides_project_defaults(self):
        gpu = "nvidia-tesla-t4"
        result = hardware(self.cloud, {"machine": "g2-standard-4"}, None, gpu, 2, None)
        self.assertEqual(result, ("n1-standard-4", gpu, 2))
        self.cloud.call.assert_not_called()


class Catalog(unittest.TestCase):
    def test_zones_and_pages(self):
        l4 = {"name": "nvidia-l4", "description": "NVIDIA L4"}
        pages = {
            "/regions/us-east1": {"zones": ["zones/us-east1-b", "zones/us-east1-a"]},
            "/zones/us-east1-a/acceleratorTypes": {
                "items": [{"name": "ct3"}, {"name": "nvidia-l4-vws"}],
                "nextPageToken": "a+b",
            },
            "/zones/us-east1-a/acceleratorTypes?pageToken=a%2Bb": {"items": [l4]},
            "/zones/us-east1-b/acceleratorTypes": {"items": [l4]},
        }
        cloud = Mock()
        cloud.call.side_effect = pages.__getitem__
        with redirect_stdout(io.StringIO()) as out:
            self.assertEqual(gpus.show(cloud, "us-east1", as_json=True), 0)
        self.assertEqual(
            json.loads(out.getvalue()),
            [
                {
                    "name": "nvidia-l4",
                    "gpu": "NVIDIA L4",
                    "zones": ["us-east1-a", "us-east1-b"],
                }
            ],
        )

    def test_empty_region(self):
        cloud = Mock()
        cloud.call.side_effect = [
            {"zones": ["z"]},
            {"warning": {"code": "NO_RESULTS_ON_PAGE"}},
        ]
        with redirect_stdout(io.StringIO()) as out:
            gpus.show(cloud, "test1")
        self.assertEqual(out.getvalue(), "No GPU types listed in test1.\n")

    def test_partial_results_fail(self):
        for pages in (
            [OSError("denied")],
            [{"warning": {"code": "UNREACHABLE"}}],
            [{"nextPageToken": "x"}] * 2,
        ):
            cloud = Mock()
            cloud.call.side_effect = [{"zones": ["z"]}, *pages]
            with (
                redirect_stdout(io.StringIO()) as out,
                self.assertRaises((ValueError, OSError)),
            ):
                gpus.show(cloud, "test1", as_json=True)
            self.assertEqual(out.getvalue(), "")
