"""Drive real layer selection, recipes and publication through simulated providers."""

import base64
import json
import threading
import unittest
from concurrent.futures import ThreadPoolExecutor
from copy import deepcopy
from dataclasses import replace
from unittest.mock import Mock, patch

from tests import test_runtime
from tests.test_cache_recipe import IMAGE
from tests.test_cache_storage import POLICY, ZONE
from vp import cache_fill, runtime
from vp.cache_objects import Conflict
from vp.cloud import ApiError

DIGEST = "e" * 64


class Store:
    """Atomic control records, immutable manifests and metadata-only payloads."""

    def __init__(self):
        self.lock = threading.Lock()
        self.records = {}
        self.payloads = {}
        self.copies = []
        self.pause = None

    def read(self, bucket, name):
        with self.lock:
            return deepcopy(self.records.get((bucket, name), (None, "0")))

    def read_pinned(self, bucket, name, generation):
        value, version = self.read(bucket, name)
        if generation != version:
            raise ValueError("Stale or corrupt runtime manifest")
        return value, version

    def write(self, bucket, name, value, generation):
        with self.lock:
            _, version = self.records.get((bucket, name), (None, "0"))
            if version != generation:
                raise Conflict("lost generation")
            if not name.startswith("control/") and generation != "0":
                raise AssertionError("Mutating immutable manifest")
            version = str(int(version) + 1)
            self.records[bucket, name] = deepcopy(value), version
            return version

    def stat(self, bucket, name):
        return self.payloads[bucket, name]

    def copy(self, origin, source, generation, bucket, name):
        original = self.stat(origin, source)
        if original["generation"] != generation or (bucket, name) in self.payloads:
            raise AssertionError("Invalid server-side copy")
        self.copies.append((origin, bucket))
        info = dict(original, generation=str(len(self.copies) + 10))
        self.payloads[bucket, name] = info
        if self.pause:
            pause, self.pause = self.pause, None
            pause()
        return info


class FillTests(unittest.TestCase):
    def setUp(self):
        project = test_runtime.RuntimeTests()
        project.setUp()
        self.addCleanup(project.doCleanups)
        self.project = project
        self.source = replace(project.source, origin="https://github.com/lab/demo.git")
        self.cloud = project.cloud
        self.cloud.project = POLICY.project
        self.cloud.service_account = POLICY.worker
        plan = runtime.plan(
            self.cloud, project.request, self.source, {"image_id": "123"}
        )
        self.policy = replace(POLICY, scope=plan["scope"])
        publisher = Mock(project=POLICY.project, account=POLICY.publisher)
        self.cache = cache_fill.Cache(self.cloud, publisher, self.policy, ZONE, IMAGE)
        self.store = Store()
        self.cache.directory = self.cache.objects = self.store
        self.remote = self.enterContext(patch("vp.git_access._probe"))
        self.remote.return_value = self.source.revision, ""
        self.enterContext(patch("vp.cache_storage.ensure", self.ensure))
        self.builds = self.enterContext(patch("vp.cache_fill.Builds")).return_value
        self.builds.submit.side_effect = self.submit
        self.builds.get.return_value = self.success()
        self.now = 1_000
        self.clock = self.enterContext(
            patch("vp.cache_fill.time", wraps=cache_fill.time)
        )
        self.clock.time.side_effect = lambda: self.now

    def ensure(self, cloud, policy, zone, scope, *, create=False):
        self.assertEqual(policy.scope, scope)
        return policy.bucket(zone)

    def submit(self, token, body):
        dest = json.loads(body["steps"][-1]["args"][-1])
        self.store.payloads[dest["bucket"], dest["object"]] = {
            "size": "100",
            "generation": "8",
            "crc32c": "AAAAAA==",
        }
        return token

    def success(self):
        value = {"generation": "8", "sha256": DIGEST, "size": 100}
        output = base64.b64encode(json.dumps(value).encode()).decode()
        return {
            "status": "SUCCESS",
            "results": {"buildStepOutputs": ["", "", "", output]},
        }

    def fill(self, zone=ZONE, layer="python", *, read=False, **options):
        method = self.cache.lookup if read else self.cache.fill
        return method(
            self.source,
            self.project.request,
            {"image_id": "123"},
            zone,
            layer,
            **options,
        )

    def test_final_policy_change_rejects_hits_before_any_fill(self):
        zone = "us-central1-a"
        self.fill(zone=zone)
        self.cache.policy = replace(self.policy, managed_folders=True)
        read = threading.Event()
        original = self.store.read_pinned

        def fetch(*args):
            result = original(*args)
            read.set()
            return result

        def inspect(*args, authorized=None, **kwargs):
            bucket = self.ensure(*args, **kwargs)
            if authorized is not None:
                authorized(bucket)
                self.assertTrue(read.wait(timeout=5))
                raise ValueError("policy changed")
            return bucket

        self.builds.submit.reset_mock()
        with (
            patch("vp.cache_storage.ensure", inspect),
            patch.object(self.store, "read_pinned", fetch),
            self.cache.registry.reading(zone) as reader,
            self.assertRaisesRegex(ValueError, "policy changed"),
        ):
            self.cache.resolve(
                self.source, self.project.request, {"image_id": "123"}, zone,
                {"python", "tools"}, preview=False, reader=reader,
            )
        self.builds.submit.assert_not_called()

    def test_reuse_only_the_original_plan_for_the_pinned_checkout_and_image(self):
        selection = {"image_id": "123"}
        req = self.project.request
        plan = runtime.plan(self.cloud, req, self.source, selection)
        req = replace(req, image=plan["image"])
        args = self.source, req, selection, ZONE, {"source"}
        with patch("vp.runtime.plan", side_effect=AssertionError):
            self.assertEqual(self.cache.resolve(*args, preview=True, plan=plan), {})
            for field in ("scope", "kind", "revision", "image", "image_id"):
                with self.subTest(field=field), self.assertRaisesRegex(ValueError, "Launch runtime"):
                    self.cache.resolve(*args, preview=True, plan={**plan, field: "changed"})

    def test_parallel_hits_share_one_project_pin_and_check_each_manifest(self):
        layers = {"python", "source", "tools"}
        expected = {name: self.fill(layer=name) for name in layers}
        barrier = threading.Barrier(2 * len(layers), timeout=5)
        read = self.store.read_pinned
        stat = self.store.stat

        def together(bucket, name, generation):
            barrier.wait()
            return read(bucket, name, generation)

        def metadata(bucket, name):
            barrier.wait()
            return stat(bucket, name)

        with (
            patch.object(self.store, "read_pinned", together),
            patch.object(self.store, "stat", metadata),
            patch("vp.cache_fill._remote") as remote,
            patch("vp.runtime.plan", wraps=runtime.plan) as plan,
        ):
            result = self.cache.resolve(
                self.source,
                self.project.request,
                {"image_id": "123"},
                ZONE,
                layers,
                preview=False,
            )
        self.assertEqual(result, expected)
        remote.assert_called_once_with(self.source)
        plan.assert_called_once()

    def test_untrusted_manifest_cannot_redirect_parallel_archive_check(self):
        hit = self.fill()
        bucket = hit["bucket"]
        original = hit["object"]
        manifest = original.removesuffix(".tar.zst") + ".json"
        self.store.records[bucket, manifest][0]["object"] = "control/retention.json"
        with (
            patch.object(self.store, "stat", wraps=self.store.stat) as stat,
            self.assertRaisesRegex(ValueError, "corrupt runtime manifest"),
        ):
            self.fill(read=True)
        stat.assert_called_once_with(bucket, original)

    def test_denied_regional_audit_stops_an_empty_cache(self):
        zone = "us-west4-a"
        with (
            patch(
                "vp.cache_storage.ensure",
                side_effect=[self.policy.bucket(ZONE), PermissionError("revoked")],
            ),
            self.assertRaisesRegex(PermissionError, "revoked"),
        ):
            self.cache.resolve(
                self.source,
                self.project.request,
                {"image_id": "123"},
                zone,
                {"python", "tools"},
                preview=False,
            )
        self.assertFalse(self.store.records)
        self.builds.submit.assert_not_called()

    def test_corrupt_hit_blocks_sibling_miss_before_writes(self):
        hit = self.fill(layer="tools")
        self.store.payloads[hit["bucket"], hit["object"]]["generation"] = "44"
        before = deepcopy(self.store.records)
        with self.assertRaisesRegex(ValueError, "receipt"):
            self.cache.resolve(
                self.source,
                self.project.request,
                {"image_id": "123"},
                ZONE,
                {"python", "tools"},
                preview=False,
            )
        self.assertEqual(self.store.records, before)
        self.builds.submit.assert_called_once()

    def test_hits_and_regional_rewrite(self):
        self.assertIsNone(self.fill(read=True))
        self.assertFalse(self.store.records)
        cold = self.fill()
        self.assertEqual(self.fill("asia-east1-c"), cold)
        self.assertEqual(self.fill(read=True), cold)
        self.assertIsNone(self.fill("us-west4-a", read=True))
        replica = self.fill("us-west4-a")
        self.assertEqual(replica["sha256"], cold["sha256"])
        self.assertNotEqual(replica["generation"], cold["generation"])
        self.assertEqual(self.store.copies[-1], (cold["bucket"], replica["bucket"]))
        self.assertEqual(self.builds.submit.call_count, 1)

    def test_bootstrap_is_gzip_and_independent_of_checkout_credentials(self):
        self.cache.github_secret = "projects/test/secrets/key/versions/1"
        cold = self.fill(layer="tools")
        self.assertTrue(cold["object"].endswith(".tar.gz"))
        self.assertEqual(self.fill(layer="tools", read=True), cold)
        self.remote.assert_not_called()
        self.builds.submit.assert_called_once()
        self.assertNotIn("availableSecrets", self.builds.submit.call_args.args[1])

    def test_source_edit_reuses_dependencies(self):
        first = self.fill()
        source = self.fill(layer="source")
        (self.project.repo / "run.py").write_text("print(42)")
        self.source = replace(self.project.commit(), origin=self.source.origin)
        self.remote.return_value = self.source.revision, ""
        self.assertEqual(first, self.fill())
        self.assertNotEqual(source["identity"], self.fill(layer="source")["identity"])
        self.assertEqual(self.builds.submit.call_count, 3)

    def test_concurrent_miss_and_expired_writer(self):
        for expired in (False, True):
            with self.subTest(expired=expired), ThreadPoolExecutor(2) as pool:
                copying, resume, waiting = (
                    threading.Event(),
                    threading.Event(),
                    threading.Event(),
                )

                def pause(copying=copying, resume=resume):
                    copying.set()
                    self.assertTrue(resume.wait(30))

                self.store.pause = pause
                self.clock.sleep.side_effect = (
                    lambda _, waiting=waiting, resume=resume: (
                        waiting.set(),
                        resume.wait(30),
                    )
                )
                layer = "source" if expired else "python"
                owner = pool.submit(self.fill, ZONE, layer)
                try:
                    self.assertTrue(copying.wait(30))
                    self.assertIsNone(self.fill(layer=layer, read=True))
                    if expired:
                        self.now += 200
                    waiter = pool.submit(self.fill, ZONE, layer)
                    if expired:
                        waiter.result(timeout=30)
                    else:
                        self.assertTrue(waiting.wait(30))
                finally:
                    resume.set()
                self.assertEqual(owner.result(), waiter.result())
        self.assertEqual(self.builds.submit.call_count, 2)
        self.assertEqual(len(self.store.copies), 3)

    def test_ambiguous_submission_reconciles_without_resubmit(self):
        def lost(token, body):
            self.builds.find.return_value = self.submit(token, body)
            raise TimeoutError("response lost")

        self.builds.submit.side_effect = lost
        with self.assertRaises(TimeoutError):
            self.fill()
        self.now += 200
        token = self.builds.find.return_value
        self.builds.find.return_value = None
        with self.assertRaisesRegex(RuntimeError, "Unresolved submission"):
            self.fill()
        self.now += 200
        self.builds.find.return_value = token
        self.assertEqual(self.fill()["build"], token)
        self.builds.submit.assert_called_once()

    def test_advertised_commit_needs_no_api_login(self):
        ref = "refs/heads/" + self.source.branch
        self.remote.return_value = f"{self.source.revision}\t{ref}", ""
        self.assertIsNone(self.fill(read=True))
        self.remote.assert_called_once_with(
            None, "git", "ls-remote", "--", self.source.origin, "HEAD", ref
        )

    def test_unpushed_or_inaccessible_commit(self):
        self.remote.return_value = None, "denied"
        with self.assertRaisesRegex(ValueError, "Push"):
            self.fill()
        self.assertFalse(self.store.records)
        self.builds.submit.assert_not_called()

    def test_definitive_rejection_allows_retry(self):
        self.builds.submit.side_effect = ApiError(403, "denied")
        with self.assertRaises(ApiError):
            self.fill()
        self.builds.submit.side_effect = self.submit
        self.assertEqual(self.fill()["sha256"], DIGEST)

    def test_bad_receipt_and_pinned_recovery(self):
        self.builds.get.return_value["results"]["buildStepOutputs"].pop()
        with self.assertRaisesRegex(ValueError, "receipt"):
            self.fill(pinned="c" * 64)
        self.now += 200
        self.builds.get.return_value = self.success()
        with self.assertRaisesRegex(ValueError, "pinned"):
            self.fill()
        self.assertFalse(self.store.copies)
        self.assertIsNone(self.fill(read=True))
        self.builds.submit.assert_called_once()

    def test_corrupt_hit_never_rebuilds(self):
        hit = self.fill()
        self.store.payloads[hit["bucket"], hit["object"]]["generation"] = "44"
        with self.assertRaisesRegex(ValueError, "receipt"):
            self.fill()
        with self.assertRaisesRegex(ValueError, "Pinned"):
            self.fill(pinned="c" * 64)
        self.builds.submit.assert_called_once()
