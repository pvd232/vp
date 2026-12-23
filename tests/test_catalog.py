"""Read-only catalogs use live provider identifiers, with no VM operations."""

import io
import json
import unittest
from contextlib import redirect_stdout
from unittest.mock import Mock

from vp import catalog


class CatalogTest(unittest.TestCase):
    def render(self, pages, resource, region=None, *, as_json=True):
        cloud = Mock()
        cloud.call.side_effect = pages.__getitem__
        with redirect_stdout(io.StringIO()) as out:
            self.assertEqual(catalog.show(cloud, resource, region, as_json=as_json), 0)
        return json.loads(out.getvalue()) if as_json else out.getvalue()

    def test_regions_paginate_and_sort(self):
        pages = {
            "/regions": {"items": [{"name": "r2"}], "nextPageToken": "a+b"},
            "/regions?pageToken=a%2Bb": {"items": [{"name": "r1"}]},
        }
        self.assertEqual(self.render(pages, "region", as_json=False), "r1\nr2\n")

    def test_zone_names(self):
        pages = {"/regions/r": {"zones": ["zones/z2", "zones/z1", "zones/z1"]}}
        self.assertEqual(
            self.render(pages, "zone", "r"), [{"name": "z1"}, {"name": "z2"}]
        )

    def test_cpu_excludes_integrated_accelerators(self):
        machine = {"name": "e2-standard-2", "guestCpus": 2, "memoryMb": 8192}
        pages = {
            "/regions/r": {"zones": ["zones/z2", "zones/z1"]},
            "/zones/z1/machineTypes": {
                "items": [
                    {"name": "g2", "accelerators": [{"guestAcceleratorCount": 1}]}
                ],
                "nextPageToken": "b",
            },
            "/zones/z1/machineTypes?pageToken=b": {"items": [machine]},
            "/zones/z2/machineTypes": {"items": [machine]},
        }
        self.assertEqual(
            self.render(pages, "cpu", "r"),
            [
                {
                    "name": "e2-standard-2",
                    "vcpus": 2,
                    "memory_mb": 8192,
                    "zones": ["z1", "z2"],
                }
            ],
        )
        self.assertIn("z1, z2", self.render(pages, "cpu", "r", as_json=False))

    def test_gpu_and_empty_catalog(self):
        pages = {"/regions/r": {"zones": []}}
        self.assertEqual(self.render(pages, "gpu", "r"), [])
        self.assertEqual(self.render(pages, "cpu", "r"), [])

    def test_invalid_arguments_never_call_cloud(self):
        for args in (("cpu",), ("gpu",), ("zone",), ("region", "r"), ("other",)):
            with self.assertRaises(ValueError):
                catalog.show(None, *args)
