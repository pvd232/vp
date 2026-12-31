"""Observe layer preparation and Compute inserts through a real admission retry."""

import tempfile
import unittest
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

from tests.test_cache_disk import URL, CacheCloud
from tests.test_cache_install import descriptor
from tests.test_vp import GPU, SUBNET, placement
from vp import cache_launch, leases, network

FIRST = "asia-east1-a"
NEXT = "us-east4-b"


def bucket(zone):
    return "vp-runtime-" + ("1" if zone.startswith("asia-east1-") else "2") * 40


class RuntimeAdmission(unittest.TestCase):
    def setUp(self):
        state = self.enterContext(tempfile.TemporaryDirectory())
        self.enterContext(patch.object(leases, "STATE", Path(state)))
        self.cloud = CacheCloud()
        self.cloud.failure = "ZONE_RESOURCE_POOL_EXHAUSTED"
        self.events = []
        self.request = replace(GPU, nat="private", cache_image=URL, cache_image_id="77")
        self.cache = Mock()
        self.cache.policy.bucket = bucket
        self.cache.image = descriptor("source", b"data")["identity"]["image"]
        self.cache.fill.side_effect = self.fill
        source = SimpleNamespace(manifests={}, revision="c" * 40)
        plan = {
            "image": leases.IMAGES["gpu"],
            "image_id": "88",
            "scope": "a" * 64,
            "layers": {name: {"key": "b" * 64} for name in ("source", "python")},
        }
        self.delivery = cache_launch.Launch(
            self.cache, source, self.request, {"match": "compatible"}, plan
        )
        self.report = {
            "project": self.cloud.project,
            "ranked": [placement(FIRST), placement(NEXT)],
            "runtime": plan,
        }
        self.enterContext(patch.object(network, "ensure", side_effect=self.private))
        provider = self.cloud.call

        def observe(path, method="GET", body=None, *, missing=False):
            if method == "POST":
                self.events.append(("insert", path.split("/")[2]))
            result = provider(path, method, body, missing=missing)
            if self.cloud.disk:
                self.cloud.disk["sourceImageId"] = "88"
            return result

        self.cloud.call = observe

    def private(self, cloud, region, policy):
        self.assertEqual(policy, "private")
        return {"subnet": SUBNET, "private_google_access": True, "create": False}

    def fill(self, source, request, selection, zone, name):
        self.events.append((name, zone))
        return dict(descriptor(name, b"data"), bucket=bucket(zone))

    def admit(self):
        return leases.admit(
            self.cloud, self.request, self.report, prepare=self.delivery.prepare
        )

    def test_stockout_prepares_new_region_before_insertion(self):
        lease = self.admit()
        manifest = self.delivery.admitted(lease)
        self.assertEqual(
            self.events,
            [
                (step, zone)
                for zone in (FIRST, NEXT)
                for step in ("python", "source", "insert")
            ],
        )
        self.assertEqual(lease["zone"], NEXT)
        self.assertEqual(manifest["region"], "us-east4")
        for layer in manifest["layers"].values():
            self.assertEqual(layer["bucket"], bucket(NEXT))
        with self.assertRaisesRegex(RuntimeError, "lease"):
            self.delivery.admitted(dict(lease, zone=FIRST))
        leases.release(self.cloud, lease["name"])
        self.assertIsNone(self.cloud.vm)
        self.assertIsNone(self.cloud.cache)

    def test_bad_replica_prevents_second_insert(self):
        def stale(*args):
            entry = self.fill(*args)
            if entry["bucket"] == bucket(NEXT):
                entry["generation"] = "latest"
            return entry

        self.cache.fill.side_effect = stale
        with self.assertRaisesRegex(ValueError, "descriptor"):
            self.admit()
        self.assertEqual(
            [zone for step, zone in self.events if step == "insert"], [FIRST]
        )
        self.assertIsNone(self.cloud.vm)
        self.assertIsNone(self.cloud.cache)
