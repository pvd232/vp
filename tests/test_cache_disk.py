"""Exercise verified cache-image admission, cost and disposable disk ownership."""

import tempfile
import unittest
from dataclasses import replace
from pathlib import Path
from unittest.mock import patch

from tests.test_vp import GATEWAY, Simulated, placement
from vp import capacity_advisor as ca
from vp import leases, lifecycle, network

IMAGE = "vp-bami-cpu-b9daee7187944791"
URL = (
    "https://www.googleapis.com/compute/v1/projects/example-project/global/images/"
    + IMAGE
)
REQ = ca.Request("gpu", "STANDARD", 1200, cache_image=URL, cache_image_id="77")


class CacheCloud(Simulated):
    def __init__(self):
        super().__init__()
        self.cache = None
        self.origin = "77"
        self.image = {
            "name": IMAGE,
            "selfLink": URL,
            "id": "77",
            "family": "vp-bami-cpu",
            "status": "READY",
            "diskSizeGb": "50",
            "architecture": "X86_64",
            "labels": {
                "managed-by": "vp",
                "verified": "yes",
                "environment-cache": "yes",
            },
        }

    def call(self, path, method="GET", body=None, missing=False):
        if path == "/global/images/" + IMAGE:
            return self.image
        if method == "GET" and path.endswith("-cache"):
            return self.cache
        result = super().call(path, method=method, body=body, missing=missing)
        if method == "POST" and self.vm and len(self.vm["disks"]) == 2:
            self.vm["disks"][1]["source"] = "disk_url-cache"
            init = body["disks"][1]["initializeParams"]
            self.cache = {
                "name": init["diskName"],
                "id": "15",
                "sizeGb": init["diskSizeGb"],
                "sourceImage": init["sourceImage"],
                "sourceImageId": self.origin,
            }
        if method == "DELETE":
            self.cache = None
        return result


class CacheDiskTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.enterContext(patch.object(leases, "STATE", Path(tmp.name)))
        self.enterContext(patch.object(network, "ensure", return_value=GATEWAY))
        self.cloud = CacheCloud()
        self.report = {
            "project": self.cloud.project,
            "ranked": [placement("us-east4-a")],
            "excluded": {},
        }

    def test_gpu_boot_and_cache_disk_types(self):
        for machine, expected in (
            ("g4-standard-48", "hyperdisk-balanced"),
            ("g2-standard-4", "pd-balanced"),
        ):
            with self.subTest(machine=machine):
                body = leases.insert_body(
                    replace(REQ, machine_type=machine),
                    "vp-gpu-1-2",
                    "a" * 32,
                    "asia-east1-a",
                    "subnet",
                    service_account="worker@example.invalid",
                    owner="b" * 32,
                )
                self.assertEqual(
                    [disk["initializeParams"]["diskType"] for disk in body["disks"]],
                    [f"zones/asia-east1-a/diskTypes/{expected}"] * 2,
                )

    def test_request_preserves_cuda_boot_and_counts_cache_quota(self):
        body = leases.insert_body(
            REQ,
            "vp-gpu-1-2",
            "a" * 32,
            "us-east4-a",
            "subnet",
            service_account="worker@example.invalid",
            owner="b" * 32,
        )
        self.assertEqual(
            body["disks"][0]["initializeParams"]["sourceImage"], leases.IMAGES["gpu"]
        )
        extra = body["disks"][1]
        self.assertFalse(extra["boot"])
        self.assertTrue(extra["autoDelete"])
        self.assertEqual(extra["deviceName"], "environment-cache")
        self.assertEqual(extra["initializeParams"]["sourceImage"], URL)
        self.assertEqual(extra["initializeParams"]["diskName"], "vp-gpu-1-2-cache")
        self.assertEqual(REQ.total_disk_gib, 170)
        with self.assertRaisesRegex(ValueError, "image builder"):
            replace(REQ, build_source="base")
        with self.assertRaisesRegex(ValueError, "exact environment"):
            replace(
                REQ, cache_image="projects/example-project/global/images/family/bami"
            )

    def test_pins_provider_cache_identity_and_confirms_cleanup(self):
        record = leases.admit(self.cloud, REQ, self.report)
        self.assertEqual(record["cache_disk_id"], "15")
        self.assertEqual(record["cache_image_id"], "77")
        self.assertEqual(record["cache_device"], "environment-cache")
        self.cloud.cache["id"] = "99"
        with self.assertRaisesRegex(RuntimeError, "replaced or disappeared"):
            leases.release(self.cloud, record["name"])
        self.assertEqual(self.cloud.removals, 0)
        self.cloud.cache["id"] = "15"
        self.cloud.vm["disks"][1]["autoDelete"] = False
        with self.assertRaisesRegex(RuntimeError, "attachment changed"):
            leases.release(self.cloud, record["name"])
        self.cloud.vm["disks"][1]["autoDelete"] = True
        self.assertEqual(
            leases.release(self.cloud, record["name"])["status"], "released"
        )
        self.assertIsNone(self.cloud.cache)

    def test_rejects_unverified_or_changed_image_before_create(self):
        for image in (
            {**self.cloud.image, "id": "78"},
            {**self.cloud.image, "diskSizeGb": "51"},
            {
                **self.cloud.image,
                "labels": {"managed-by": "vp", "verified": "no"},
            },
        ):
            self.cloud.image = image
            with self.assertRaisesRegex(
                RuntimeError, "unverified, replaced or too large"
            ):
                leases.admit(self.cloud, REQ, self.report)
        self.assertEqual(self.cloud.attempts, [])
        with self.assertRaisesRegex(ValueError, "active project"):
            leases.admit(
                self.cloud,
                replace(
                    REQ, cache_image=URL.replace("example-project", "another-project")
                ),
                self.report,
            )
        self.assertEqual(self.cloud.attempts, [])

    def test_wrong_origin_rolls_back_own_disposable_disks(self):
        self.cloud.origin = "78"
        with self.assertRaisesRegex(RuntimeError, "differs from request"):
            leases.admit(self.cloud, REQ, self.report)
        self.assertEqual(self.cloud.removals, 1)
        self.assertIsNone(self.cloud.cache)

    def test_gpu_verifier_attaches_cache_without_a_service_account(self):
        self.cloud.service_account = None
        record = leases.admit(self.cloud, replace(REQ, test_image=True), self.report)
        self.assertTrue(record["test_image"])
        self.assertNotIn("serviceAccounts", self.cloud.vm)
        leases.release(self.cloud, record["name"])

    def test_cost_counts_attached_cache(self):
        self.assertEqual(
            lifecycle._storage_size(
                {"disks": [{"boot": True, "diskSizeGb": "120"}, {"diskSizeGb": "50"}]}
            ),
            170,
        )
        self.assertIsNone(
            lifecycle._storage_size(
                {"disks": [{"boot": True, "diskSizeGb": "120"}, {}]}
            )
        )


if __name__ == "__main__":
    unittest.main()
