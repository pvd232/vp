"""Exercise the runtime registry with generation-checked objects and a fixed clock."""

import unittest
from threading import Barrier
from unittest.mock import Mock, patch

from tests.test_cache_fill import Store
from tests.test_cache_install import descriptor
from tests.test_cache_recipe import IMAGE
from tests.test_cache_storage import POLICY, ZONE
from vp import cache_fill, runtime_inputs
from vp.cache_objects import Conflict
from vp.cache_retention import GRACE, run

REGION = "asia-east1"


class RetentionStore(Store):
    def __init__(self):
        super().__init__()
        self.deleted = []

    def inventory(self, bucket, prefix):
        result = {
            name: {"generation": generation}
            for (location, name), (_, generation) in self.records.items()
            if location == bucket and name.startswith(prefix)
        }
        result.update(
            {
                name: dict(info)
                for (location, name), info in self.payloads.items()
                if location == bucket and name.startswith(prefix)
            }
        )
        return result

    def delete(self, bucket, name, generation):
        with self.lock:
            key = bucket, name
            if key in self.records:
                objects = self.records
                current = objects[key][1]
            elif key in self.payloads:
                objects = self.payloads
                current = objects[key]["generation"]
            else:
                return False
            if generation != current:
                raise Conflict("Object changed")
            del objects[key]
            self.deleted.append((bucket, name, generation))
            return True


class RetentionCase(unittest.TestCase):
    def setUp(self):
        self.now = 1000
        self.enterContext(patch("vp.cache_retention.time")).time.side_effect = lambda: (
            self.now
        )
        self.enterContext(patch("vp.cache_storage.ensure", self.ensure))
        self.launcher = Mock(project=POLICY.project)
        self.launcher.call.side_effect = self.call
        self.live = {}
        self.info = {"softDeletePolicy": {"retentionDurationSeconds": "604800"}}
        publisher = Mock(project=POLICY.project, account=POLICY.publisher)
        self.cache = cache_fill.Cache(self.launcher, publisher, POLICY, ZONE, IMAGE)
        self.store = RetentionStore()
        self.cache.directory = self.cache.objects = self.store
        self.registry = self.cache.registry
        self.bucket = self.registry.home

    def ensure(self, cloud, policy, zone, scope, *, create=False):
        self.assertEqual(scope, policy.scope)
        return policy.bucket(zone)

    def test_reader_checks_predicted_region_concurrently_and_only_once(self):
        together = Barrier(2)
        zone = "us-central1-a"

        def check(*args, **kwargs):
            together.wait(timeout=5)
            return self.ensure(*args, **kwargs)

        with patch("vp.cache_storage.ensure", check), self.registry.reading(zone) as reader:
            self.assertEqual(reader.take(self.cache), (POLICY.scope, self.bucket))
            self.assertEqual(reader.take_target(self.cache, zone)[0].result(), POLICY.bucket(zone))
            self.assertEqual(reader.take_target(self.cache, zone), (None, None))

    def test_predicted_region_cannot_authorize_another_placement(self):
        zone = "us-central1-a"
        with self.registry.reading(zone) as reader:
            self.assertEqual(reader.take_target(self.cache, "us-west1-b"), (None, None))
            self.assertEqual(reader.take_target(self.cache, zone), (None, None))

    def call(self, path, *, missing=False):
        if "/instances/" in path:
            self.assertTrue(missing)
            return self.live.get(path.split("/")[-1])
        return self.info

    def layer(self, name, letter, region):
        zone = region + "-a"
        bucket = POLICY.bucket(zone)
        item = descriptor(name, letter.encode())
        item["identity"].update(key=letter * 64, image=IMAGE)
        key = runtime_inputs.fingerprint(item["identity"])
        path = f"control/{key}.json"
        row, version = self.store.read(self.bucket, path)
        if not row:
            row = {
                "identity": item["identity"],
                "sha256": item["sha256"],
                "replicas": {},
            }
        if bucket in row["replicas"]:
            return cache_fill.verified_replica(self.cache, row, bucket)
        prefix = f"committed/{key}/" + letter * 32
        item.update(
            bucket=bucket,
            object=prefix + runtime_inputs.archive_suffix(name),
            crc32c="AAAAAA==",
        )
        self.store.payloads[bucket, item["object"]] = {
            key: item[key] for key in ("generation", "size", "crc32c")
        }
        manifest = prefix + ".json"
        row["replicas"][bucket] = {
            "zone": zone,
            "manifest": manifest,
            "generation": self.store.write(bucket, manifest, item, "0"),
            "fingerprint": runtime_inputs.fingerprint(item),
        }
        self.store.write(self.bucket, path, row, version)
        return item

    def remember(self, letter, region=REGION, deadline=0):
        manifest = {
            "kind": "gpu",
            "region": region,
            "revision": letter * 40,
            "layers": {
                "source": self.layer("source", letter, region),
                "python": self.layer("python", "f", region),
                "tools": self.layer("tools", "e", region),
            },
        }
        lease = {
            "name": f"vp-gpu-1000-{ord(letter)}",
            "zone": region + "-a",
            "deadline": deadline,
        }
        return self.registry.remember(manifest, "1234", lease)

    def rows(self):
        return run(self.cache, "list")["runtimes"]

    def promote(self, key, profile="gpu"):
        return run(self.cache, "promote", runtime=key, profile=profile)

    def collect(self, apply=False, region=REGION):
        return run(self.cache, "collect", region=region, apply=apply)

    def expired(self):
        old, new = self.remember("a"), self.remember("b")
        self.promote(old)
        self.promote(new)
        self.now += GRACE
        return old, new


class RetentionTests(RetentionCase):
    def test_only_the_last_superseded_profile_starts_the_clock(self):
        old, new = self.remember("a"), self.remember("b")
        west = self.remember("a", "us-west4")
        self.promote(west)
        self.promote(old)
        self.promote(old, "train")
        self.promote(new)
        self.now += GRACE * 2
        self.assertEqual(self.rows()[old]["profiles"], ["train"])
        self.assertIsNone(self.rows()[old]["retired_at"])
        self.assertFalse(self.collect(True)["eligible"])
        self.promote(new, "train")
        retired = self.now
        self.now += GRACE
        self.promote(new, "train")
        rows = self.rows()
        self.assertEqual(rows[old]["retired_at"], retired)
        self.assertCountEqual(rows[new]["profiles"], ["gpu", "train"])
        self.assertEqual(rows[west]["profiles"], ["gpu"])
        self.assertEqual(self.collect(True)["eligible"], [old])
        self.assertFalse(self.collect(True, "us-west4")["eligible"])
        self.promote(west)

    def test_rollback_restores_current_and_resets_retirement(self):
        old, new = self.expired()
        self.promote(old)
        rows = self.rows()
        self.assertIsNone(rows[old]["retired_at"])
        self.assertEqual(rows[old]["profiles"], ["gpu"])
        self.assertEqual(rows[new]["retired_at"], self.now)
        self.assertFalse(self.collect(True)["eligible"])
        self.now += GRACE
        self.assertEqual(self.collect()["eligible"], [new])
        self.promote(new)
        self.assertEqual(self.rows()[old]["retired_at"], self.now)
        self.assertFalse(self.collect(True)["eligible"])

    def test_exact_day_30_and_shared_dependency(self):
        old, new = self.expired()
        self.now -= 1
        self.assertFalse(self.collect(True)["eligible"])
        self.now += 1
        rows = self.rows()
        current = set(rows[new]["evidence"]["layers"])
        old_layers = set(rows[old]["evidence"]["layers"])
        self.assertEqual(len(old_layers & current), 2)
        before = self.registry.read()
        preview = self.collect()
        self.assertEqual(self.registry.read(), before)
        self.assertEqual(preview["eligible"], [old])
        self.assertEqual(set(preview["targets"]), old_layers - current)
        self.assertEqual(set(preview["retained_layers"]), current)
        self.assertEqual(preview["soft_delete_seconds"], 604800)
        self.assertFalse(self.store.deleted)
        report = self.collect(True)
        receipt, _ = self.store.read(self.bucket, report["receipt"])
        self.assertEqual(receipt, report["removed"])
        self.assertEqual(receipt["targets"], preview["targets"])
        (target,) = preview["targets"].values()
        self.assertEqual(len(target["files"]), 2)
        self.assertCountEqual(
            self.store.deleted,
            [(self.bucket, name, gen) for name, gen in target["files"].items()],
        )
        self.assertEqual(self.rows(), {new: rows[new]})
        self.assertFalse(self.collect(True)["eligible"])
        self.assertEqual(len(self.store.deleted), 2)

    def test_pin_and_recovery_are_independent(self):
        old, _ = self.expired()
        run(self.cache, "pin", runtime=old)
        self.now += GRACE * 10
        self.assertFalse(self.collect(True)["eligible"])
        run(self.cache, "pin", runtime=old, recovery=True)
        run(self.cache, "unpin", runtime=old)
        self.assertTrue(self.rows()[old]["recovery"])
        self.assertFalse(self.rows()[old]["pin"])
        self.assertFalse(self.collect(True)["eligible"])
        run(self.cache, "unpin", runtime=old, recovery=True)
        self.assertEqual(self.collect()["eligible"], [old])
        self.assertFalse(self.store.deleted)

    def test_replay_extends_lease_without_advancing_current(self):
        old, new = self.expired()
        retired = self.rows()[old]["retired_at"]
        self.assertEqual(self.remember("a", deadline=self.now + 1), old)
        self.remember("a", deadline=self.now)
        rows = self.rows()
        self.assertEqual(rows[old]["retired_at"], retired)
        self.assertEqual(rows[old]["profiles"], [])
        self.assertEqual(rows[new]["profiles"], ["gpu"])
        self.assertFalse(self.collect(True)["eligible"])
        self.now += 1
        (name,) = rows[old]["workers"]
        self.live[name] = {"status": "TERMINATED"}
        self.assertFalse(self.collect(True)["eligible"])
        self.live.clear()
        self.assertEqual(self.collect()["eligible"], [old])
        self.assertFalse(self.store.deleted)

    def test_last_reader_must_exit_before_collection(self):
        old, _ = self.expired()
        with self.registry.reading():
            with self.cache.registry.reading():
                self.assertEqual(self.collect(True)["readers"], 2)
            self.assertFalse(self.collect(True)["eligible"])
        self.assertFalse(self.store.deleted)
        self.assertEqual(self.collect()["eligible"], [old])

    def test_invalid_replacement_does_not_displace_current(self):
        old, new = self.remember("a"), self.remember("b")
        self.promote(old)
        before = self.registry.read()
        source = self.layer("source", "b", REGION)
        self.store.payloads[self.bucket, source["object"]]["generation"] = "101"
        with self.assertRaises(ValueError):
            self.promote(new)
        self.assertEqual(self.registry.read(), before)
