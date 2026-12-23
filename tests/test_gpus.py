"""Regional GPU catalog tests with no cloud access."""

import io
import json
import unittest
from contextlib import redirect_stdout
from unittest.mock import Mock

from vp import gpus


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
