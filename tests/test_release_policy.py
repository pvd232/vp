"""Observe real release requests against disposable simulated workers."""

import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from vp import leases, network
from vp.capacity_advisor import Request
from tests.test_vp import CPU, GATEWAY, GPU, Simulated, placement

BUILDER = Request("cpu", "STANDARD", 1800, build_source="base")


class ReleasePolicy(unittest.TestCase):
    def setUp(self):
        root = self.enterContext(tempfile.TemporaryDirectory())
        self.enterContext(patch.object(leases, "STATE", Path(root)))
        self.enterContext(patch.object(network, "ensure", return_value=GATEWAY))

    def launch(self, request):
        cloud = Simulated()
        report = {"project": cloud.project, "ranked": [placement("us-east4-a")]}
        if request is GPU:
            report["repository_id"] = "d" * 32
        return cloud, leases.admit(cloud, request, report)

    def check_release(self, cloud, record, *, allowed=False):
        leases.save(record)
        name = record["name"]
        expected = [f"/zones/{record['zone']}/instances/{name}"] if allowed else []
        deletes = []
        original = cloud.call

        def observe(path, method="GET", *args, **kwargs):
            if method == "DELETE":
                deletes.append(path)
            return original(path, method, *args, **kwargs)

        with patch.object(cloud, "call", observe):
            if allowed:
                leases.release(cloud, name)
            else:
                with self.assertRaises(RuntimeError):
                    leases.release(cloud, name)
        self.assertEqual(deletes, expected)

    def test_agreement(self):
        """One DELETE goes to the agreed instance for each supported disk layout."""
        for request in (CPU, GPU, BUILDER):
            with self.subTest(request=request):
                cloud, record = self.launch(request)
                self.check_release(cloud, record, allowed=True)
        cloud, record = self.launch(BUILDER)
        del cloud.vm["disks"][1]["boot"]
        self.check_release(cloud, record, allowed=True)

    def test_reject_mismatch(self):
        """Matching IDs cannot substitute for the target name or a nonboot attachment."""
        cloud, record = self.launch(BUILDER)
        with patch.dict(cloud.target, name="other-target"):
            self.check_release(cloud, record)
        with patch.object(cloud, "target", None):
            self.check_release(cloud, record)
        extra = cloud.vm["disks"][1]
        for change in (
            {"boot": True},
            {"boot": 0},
            {"deviceName": "other"},
            {"source": "other-target"},
            {"autoDelete": 1},
        ):
            with self.subTest(change=change), patch.dict(extra, change):
                self.check_release(cloud, record)

    def test_reject_matching_invalid_ids(self):
        cloud, record = self.launch(BUILDER)
        for key, resource in (
            ("id", cloud.vm),
            ("disk_id", cloud.disk),
            ("target_id", cloud.target),
        ):
            for value in (None, "", " ", "other", "３", 1, True):
                with (
                    self.subTest(key=key, value=value),
                    patch.dict(resource, id=value),
                ):
                    self.check_release(cloud, dict(record, **{key: value}))

    def test_reject_invalid_boot_disk(self):
        cloud, record = self.launch(CPU)
        boot = cloud.vm["disks"][0]
        for change in ({"boot": "false"}, {"boot": 1}, {"autoDelete": "true"}):
            with self.subTest(change=change), patch.dict(boot, change):
                self.check_release(cloud, record)
        for link in ("", " \t", None):
            with (
                self.subTest(link=link),
                patch.dict(boot, source=link),
                patch.dict(cloud.disk, selfLink=link),
            ):
                self.check_release(cloud, record)
