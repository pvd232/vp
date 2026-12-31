"""Only successful, matching and recent plan forecasts may be replayed."""

import json
import tempfile
import unittest
from argparse import Namespace
from dataclasses import replace
from pathlib import Path
from unittest.mock import patch

from vp import config, preview_cache, worker


class Forecast(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.enterContext(patch.object(preview_cache, "ROOT", self.root / "cache"))
        self.clock = self.enterContext(patch.object(preview_cache, "time"))
        self.clock.time.return_value = 1000
        self.args = Namespace(kind="gpu", project=".", plan=True, refresh=False)
        self.settings = config.Settings(
            project="cloud-test", account="owner@example.org"
        )
        self.source = worker.Source(
            "demo", "main", "a" * 40, "https://github.com/lab/demo", self.root, {}
        )
        self.options = {}
        row = {
            "source": "zonal capacity advisor",
            "obtainability": 0.9,
            "estimated_spot_seconds": 3600,
            "checked_at": 990,
            "compute_usd_per_hour": 0.3,
        }
        self.report = {
            "machine": "g2-standard-4",
            "model": "SPOT",
            "excluded": {},
            "ranked": [row, dict(row, checked_at=980)],
        }

    def lookup(self):
        return preview_cache.lookup(self.args, self.settings, self.options, self.source)

    def publish(self):
        key, hit = self.lookup()
        self.assertIsNotNone(key)
        self.assertIsNone(hit)
        preview_cache.save(key, self.report)

    def test_report_cannot_extend_price_lifetime(self):
        # At time 1000 the price is one second short of a day old.
        self.report["catalog_fetched_utc"] = "1969-12-31T00:16:41+00:00"
        self.publish()
        self.assertIsNotNone(self.lookup()[1])
        self.clock.time.return_value += 1
        self.assertIsNone(self.lookup()[1])

    def test_oldest_timestamp_and_refresh(self):
        self.publish()
        self.source = replace(self.source, dirty=True)
        hit = self.lookup()[1]
        self.assertEqual(hit["preview_age_seconds"], 20)
        self.assertTrue(hit["dirty"])
        self.clock.time.return_value = 980 + preview_cache.ADVICE_TTL
        self.assertIsNone(self.lookup()[1])
        self.clock.time.return_value = 989
        self.assertIsNone(self.lookup()[1])
        self.clock.time.return_value = 1000
        self.args.refresh = True
        self.assertIsNone(self.lookup()[1])
        self.args.refresh = False
        self.assertIsNone(self.lookup()[1])

    def test_placement_does_not_extend_inventory_freshness(self):
        self.report["inventory_checked_at"] = 1001 - preview_cache.FRESH_SECONDS
        self.publish()
        self.assertIsNotNone(self.lookup()[1])
        self.clock.time.return_value = 1001
        self.assertIsNone(self.lookup()[1])

    def test_private_handoff_revalidated_and_never_saved(self):
        path = self.args.handoff = self.root / "publisher.json"
        stage = {
            "image": "projects/cloud-test/global/images/publisher",
            "image_id": "17",
            "token_secret": "projects/cloud-test/secrets/secret/versions/1",
            "service_account": "publisher@cloud-test.iam.gserviceaccount.com",
            "repository": "lab/output",
            "disk_gib": 100,
        }
        path.write_text(json.dumps(stage))
        path.chmod(0o600)
        self.publish()  # Missing handoff in the report cannot match.
        self.report["handoff"] = stage
        self.publish()
        self.assertEqual(self.lookup()[1]["handoff"], stage)
        (record,) = preview_cache.ROOT.iterdir()
        self.assertNotIn("token_secret", record.read_text())
        path.chmod(0o644)
        self.assertEqual(self.lookup(), (None, None))
        path.chmod(0o600)
        path.write_text(json.dumps(dict(stage, disk_gib=50)))
        self.assertIsNone(self.lookup()[1])

    def test_source_and_launch_identity(self):
        self.publish()
        original = self.source
        for change in (
            {"revision": "b" * 40},
            {"branch": "next"},
            {"origin": "https://github.com/other/demo"},
        ):
            self.source = replace(original, **change)
            self.assertIsNone(self.lookup()[1])
        self.source = original
        self.args.plan = False
        self.assertEqual(self.lookup(), (None, None))
        self.args.plan = True
        self.args.restore = ""
        self.assertEqual(self.lookup(), (None, None))

    def test_bare_key_and_corruption(self):
        self.args.project = self.source = None
        self.publish()
        self.assertIsNotNone(self.lookup()[1])
        account = self.settings
        self.settings = replace(account, account="other@example.org")
        self.assertIsNone(self.lookup()[1])
        self.settings = account
        self.args.zone = "asia-east1-a"
        self.assertIsNone(self.lookup()[1])
        self.args.zone = None
        self.options["count"] = 2
        self.assertIsNone(self.lookup()[1])
        self.options.clear()
        (record,) = preview_cache.ROOT.iterdir()
        record.write_text(record.read_text().replace("0.3", "0.1"))
        self.assertIsNone(self.lookup()[1])
        self.publish()
        record.chmod(0o644)
        self.assertIsNone(self.lookup()[1])

    def test_do_not_save_partial_results(self):
        key, _ = self.lookup()
        for changes in (
            {"ranked": []},
            {"pricing_error": "offline"},
            {"ranked": [dict(self.report["ranked"][0], estimated_spot_seconds=None)]},
            {"ranked": [dict(self.report["ranked"][0], obtainability=True)]},
            {"excluded": {"region": "denied"}},
            {"ranked": [dict(self.report["ranked"][0], checked_at=float("nan"))]},
        ):
            preview_cache.save(key, self.report | changes)
            self.assertIsNone(self.lookup()[1])
