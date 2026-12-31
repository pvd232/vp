"""Interleave real registry changes with the collector at its storage boundary."""

from unittest.mock import patch

from tests.test_retention import RetentionCase
from vp.cache_objects import Conflict
from vp.cache_retention import INDEX, run


class CollectionTests(RetentionCase):
    def test_pin_between_inventory_and_intent_wins(self):
        old, _ = self.expired()
        write = self.store.write

        def race(bucket, path, data, generation):
            if path == INDEX and data["pending"]:
                run(self.cache, "pin", runtime=old)
            return write(bucket, path, data, generation)

        with (
            patch.object(self.store, "write", side_effect=race),
            self.assertRaises(Conflict),
        ):
            self.collect(True)
        self.assertTrue(self.rows()[old]["pin"])
        self.assertFalse(self.store.deleted)

    def test_resume_after_interrupted_delete_blocks_new_readers_and_pins(self):
        old, new = self.expired()
        delete = self.store.delete

        def interrupt(*args):
            delete(*args)
            raise TimeoutError()

        with (
            patch.object(self.store, "delete", side_effect=interrupt),
            self.assertRaises(TimeoutError),
        ):
            self.collect(True)
        self.assertEqual(len(self.store.deleted), 1)
        self.assertIn("pending", self.collect())
        with self.assertRaises(ValueError):
            run(self.cache, "pin", runtime=old)
        with self.assertRaises(ValueError), self.registry.reading():
            self.fail("Acquired a reader during collection")
        with self.assertRaises(ValueError):
            self.collect(True, region="us-west4")
        self.collect(True)
        self.assertEqual(set(self.rows()), {new})
        self.assertEqual(len(self.store.deleted), 2)
        self.assertFalse(self.collect(True)["eligible"])

    def test_durable_receipt_before_lost_final_response(self):
        self.expired()
        write = self.store.write

        def interrupt(bucket, path, data, generation):
            if path == INDEX and data["pending"] is None:
                raise TimeoutError()
            return write(bucket, path, data, generation)

        with (
            patch.object(self.store, "write", side_effect=interrupt),
            self.assertRaises(TimeoutError),
        ):
            self.collect(True)
        self.assertEqual(len(self.store.deleted), 2)
        receipt = self.collect(True)["receipt"]
        self.assertIn((self.bucket, receipt), self.store.records)
        self.assertEqual(len(self.store.deleted), 2)

    def test_generation_change_and_incomplete_inventory_prevent_deletion(self):
        self.expired()
        with (
            patch.object(self.store, "inventory", return_value={}),
            self.assertRaises(ValueError),
        ):
            self.collect(True)
        self.assertFalse(self.store.deleted)
        delete = self.store.delete

        def race(bucket, name, generation):
            self.store.payloads[bucket, name]["generation"] = "551"
            return delete(bucket, name, generation)

        with (
            patch.object(self.store, "delete", side_effect=race),
            self.assertRaises(Conflict),
        ):
            self.collect(True)
        self.assertFalse(self.store.deleted)
        self.assertIn("pending", self.collect())

    def test_untracked_objects_are_inventory_only(self):
        self.expired()
        name = "candidate/" + "1" * 32 + ".tar.zst"
        extra = "committed/" + "a" * 64 + "/" + "1" * 32 + ".json"
        for key in (name, extra):
            self.store.payloads[self.bucket, key] = {"generation": "22"}
        result = self.collect(True)
        self.assertEqual(result["untracked"], [extra])
        self.assertEqual(result["candidates"], [name])
        for key in (name, extra):
            self.assertIn((self.bucket, key), self.store.payloads)

    def test_resume_rechecks_bucket_and_manifest_before_deleting_payload(self):
        self.expired()
        with (
            patch.object(self.store, "delete", side_effect=TimeoutError),
            self.assertRaises(TimeoutError),
        ):
            self.collect(True)
        self.info["versioning"] = {"enabled": True}
        with self.assertRaises(ValueError):
            self.collect(True)
        del self.info["versioning"]
        self.info["softDeletePolicy"]["retentionDurationSeconds"] = "0"
        with self.assertRaises(ValueError):
            self.collect(True)
        self.info["softDeletePolicy"]["retentionDurationSeconds"] = "604800"
        pending = self.collect()["pending"]
        (entry,) = pending["targets"].values()
        path = next(name for name in entry["files"] if name.endswith(".json"))
        key = (self.bucket, path)
        self.store.records[key] = (self.store.records[key][0], "1009")
        with self.assertRaises(Conflict):
            self.collect(True)
        self.assertFalse(self.store.deleted)
