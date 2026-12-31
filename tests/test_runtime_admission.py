"""Observe layer preparation and Compute inserts through a real admission retry."""

import json
import tempfile
import unittest
from dataclasses import replace
from pathlib import Path
from threading import Barrier
from types import SimpleNamespace
from unittest.mock import Mock, patch

from tests import test_cache_fill
from tests.test_cache_install import descriptor
from tests.test_vp import GPU, SUBNET, Simulated, placement
from vp import cache_launch, leases, network

FIRST = "asia-east1-a"
NEXT = "us-east4-b"


def bucket(zone):
    return "vp-runtime-" + ("1" if zone.startswith("asia-east1-") else "2") * 40


class RuntimeAdmission(unittest.TestCase):
    def setUp(self):
        state = self.enterContext(tempfile.TemporaryDirectory())
        self.enterContext(patch.object(leases, "STATE", Path(state)))
        self.cloud = Simulated()
        self.cloud.failure = "ZONE_RESOURCE_POOL_EXHAUSTED"
        self.events = []
        image = "projects/deeplearning-platform-release/global/images/common-cu129-ubuntu-2404-nvidia-580-v20261215"
        self.request = replace(GPU, nat="private", image=image)
        self.cache = Mock()
        self.cache.policy.bucket = bucket
        self.cache.image = descriptor("source", b"data")["identity"]["image"]
        self.cache.resolve.side_effect = self.resolve
        source = SimpleNamespace(manifests={}, revision="c" * 40)
        plan = {
            "image": image,
            "image_id": "88",
            "scope": "a" * 64,
            "layers": {
                name: {"key": "b" * 64} for name in ("source", "python", "tools")
            },
        }
        self.delivery = cache_launch.Launch(
            self.cache, source, self.request, {"image_id": "88"}, plan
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
                self.cloud.disk.update(sourceImage=image, sourceImageId="88")
            return result

        self.cloud.call = observe

    def private(self, cloud, region, policy):
        self.assertEqual(policy, "private")
        return {"subnet": SUBNET, "private_google_access": True, "create": False}

    def resolve(self, source, request, selection, zone, layers, *, preview, reader, plan):
        self.assertIs(plan, self.delivery.plan)
        return {
            name: self.fill(source, request, selection, zone, name)
            for name in sorted(layers)
        }

    def fill(self, source, request, selection, zone, name):
        self.events.append((name, zone))
        return dict(descriptor(name, b"data"), bucket=bucket(zone), build="build")

    def admit(self):
        return leases.admit(
            self.cloud, self.request, self.report, prepare=self.delivery.prepare
        )

    def test_never_accept_a_source_only_manifest(self):
        plan = dict(self.report["runtime"], layers={"source": {"key": "b" * 64}})
        with self.assertRaisesRegex(ValueError, "Incomplete regional runtime"):
            cache_launch.Launch(
                self.cache, self.delivery.source, self.request, {"match": "exact"}, plan
            )
        self.assertFalse(
            cache_launch.admissible(True, True, True, ["source"], ["source"])
        )
        self.assertEqual(self.events, [])

    def test_unknown_layer_cannot_disappear_from_admission(self):
        plan = self.report["runtime"]
        plan["layers"]["extra"] = {"key": "b" * 64}
        with self.assertRaisesRegex(ValueError, "Incomplete regional runtime"):
            cache_launch.Launch(
                self.cache, self.delivery.source, self.request, {"image_id": "88"}, plan
            )
        self.assertEqual(self.events, [])

    def test_partial_batch_stops_before_allocation(self):
        self.cache.resolve.side_effect = None
        self.cache.resolve.return_value = {}
        with self.assertRaisesRegex(ValueError, "Incomplete regional runtime"):
            self.admit()
        self.assertEqual(self.events, [])

    def test_missing_profile_stops_before_allocation(self):
        with (
            patch.object(cache_launch, "ROOT", leases.STATE),
            self.assertRaisesRegex(ValueError, "Missing runtime profile"),
        ):
            cache_launch.profile(self.cloud, "a" * 64)
        self.assertEqual(self.events, [])

    def test_stockout_prepares_new_region_before_insertion(self):
        lease = self.admit()
        manifest = self.delivery.admitted(lease)
        self.assertEqual(
            self.events,
            [
                (step, zone)
                for zone in (FIRST, NEXT)
                for step in ("python", "source", "tools", "insert")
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
        self.assertIsNone(self.cloud.disk)

    def test_only_verified_workers_record_restart_evidence(self):
        lease = self.admit()
        manifest = self.delivery.admitted(lease)
        path = leases.path_for(lease["name"], lease["owner"])
        self.cache.registry.remember.return_value = "a" * 64
        self.cache.build_seconds = 0
        ready = dict(
            manifest,
            verified=True,
            cuda_ready=True,
            fingerprint=cache_launch.runtime_inputs.fingerprint(manifest),
            layers={k: v["identity"]["key"] for k, v in manifest["layers"].items()},
        )
        with patch("subprocess.check_output") as read:
            read.return_value = b"{}"
            host = (lease, ["ssh"], [])
            with self.assertRaisesRegex(RuntimeError, "did not confirm"):
                self.delivery.finish(host, self.report["runtime"])
            self.assertNotIn("runtime_id", json.loads(path.read_bytes()))
            read.return_value = json.dumps(ready)
            self.delivery.finish(host, self.report["runtime"])
            self.assertEqual(json.loads(path.read_bytes())["runtime_id"], "a" * 64)

    def test_bad_replica_prevents_second_insert(self):
        original = self.fill

        def stale(*args):
            entry = original(*args)
            if entry["bucket"] == bucket(NEXT):
                entry["generation"] = "latest"
            return entry

        self.fill = stale
        with self.assertRaisesRegex(ValueError, "descriptor"):
            self.admit()
        self.assertEqual(
            [zone for step, zone in self.events if step == "insert"], [FIRST]
        )
        self.assertIsNone(self.cloud.vm)
        self.assertIsNone(self.cloud.disk)


class ManifestChecks(unittest.TestCase):
    def test_git_preflight_applies_once_to_the_exact_checkout(self):
        fixture = test_cache_fill.FillTests()
        fixture.setUp()
        self.addCleanup(fixture.doCleanups)
        cache, source = fixture.cache, fixture.source
        (fixture.project.repo / "job.py").write_text("print(42)")
        changed = replace(fixture.project.commit(), origin=source.origin)
        args = fixture.project.request, {"image_id": "123"}, NEXT, {"source"}

        for checkout in (
            source,
            replace(source, branch="other"),
            replace(source, origin="git@github.com:lab/demo.git"),
            changed,
        ):
            with self.subTest(checkout=checkout):
                fixture.remote.return_value = (source.revision, "")
                cache.verify_revision(source)
                fixture.remote.return_value = (None, "offline")
                if checkout == source:
                    self.assertEqual(cache.resolve(source, *args, preview=True), {})
                with self.assertRaisesRegex(ValueError, "Cannot verify the project commit"):
                    cache.resolve(checkout, *args, preview=True)

    def test_preview_overlaps_both_bucket_checks_and_git_without_writes(self):
        fixture = test_cache_fill.FillTests()
        fixture.setUp()
        self.addCleanup(fixture.doCleanups)
        checks = Barrier(3, timeout=5)

        def inspect(cloud, policy, zone, scope, *, create=False):
            self.assertFalse(create)
            checks.wait()
            return fixture.ensure(cloud, policy, zone, scope)

        with (
            patch("vp.cache_storage.ensure", inspect),
            patch("vp.cache_fill._remote", side_effect=lambda source: checks.wait()),
            patch.object(fixture.store, "write", side_effect=AssertionError),
        ):
            found = fixture.cache.resolve(
                fixture.source,
                fixture.project.request,
                {"image_id": "123"},
                NEXT,
                {"python", "source", "tools"},
                preview=True,
            )
        self.assertEqual(found, {})
        fixture.builds.submit.assert_not_called()

    def test_share_bucket_checks_but_verify_every_object_on_each_launch(self):
        fixture = test_cache_fill.FillTests()
        fixture.setUp()
        self.addCleanup(fixture.doCleanups)
        cache = fixture.cache
        layers = ("python", "source", "tools")
        entries = {name: fixture.fill(NEXT, name) for name in layers}
        args = fixture.source, fixture.project.request, {"image_id": "123"}, NEXT, layers
        with (
            patch("vp.cache_storage.ensure", wraps=fixture.ensure) as ensure,
            patch.object(cache.objects, "stat", wraps=cache.objects.stat) as stat,
        ):
            for preview in (True, False):
                self.assertEqual(cache.resolve(*args, preview=preview), entries)
                self.assertCountEqual(
                    [call.args[2] for call in ensure.call_args_list],
                    [cache.directory_zone, NEXT],
                )
                self.assertEqual(stat.call_count, len(layers))
                ensure.reset_mock()
                stat.reset_mock()
            with cache.registry.reading() as reader:
                ensure.reset_mock()
                cache.resolve(*args, preview=False, reader=reader)
                self.assertEqual([c.args[2] for c in ensure.call_args_list], [NEXT])
                ensure.reset_mock()
                cache.resolve(*args, preview=False, reader=reader)
                self.assertCountEqual(
                    [c.args[2] for c in ensure.call_args_list],
                    [cache.directory_zone, NEXT],
                )
            with cache.registry.reading() as expired:
                pass
            stat.reset_mock()
            ensure.side_effect = ValueError("Access revoked")
            with self.assertRaisesRegex(ValueError, "Access revoked"):
                cache.resolve(*args, preview=False, reader=expired)
            stat.assert_not_called()
