"""Only fresh, exact Spot observations may cross forecast requests."""

import json
import tempfile
import unittest
from dataclasses import replace
from pathlib import Path
from unittest.mock import patch

from tests.test_vp import GATEWAY, shard
from vp import capacity_advisor as ca
from vp.cloud import ApiError, Cloud
from vp.config import Settings

REGIONS = ("asia-east1", "asia-east2")
A, B = "asia-east1-a", "asia-east1-b"


class AdviceCache(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory())) / "advice"
        self.enterContext(patch.object(ca, "ADVICE_ROOT", self.root))
        self.clock = self.enterContext(patch.object(ca, "time"))
        self.clock.time.return_value = 1000
        self.route = self.enterContext(patch.object(ca, "egress", return_value=GATEWAY))
        with patch.object(Cloud, "refresh"):
            self.cloud = Cloud(Settings(project="test-cloud", account="alice@example.org"))
        self.call = self.enterContext(patch.object(self.cloud, "call", side_effect=self.request))
        self.req = ca.Request("gpu", "SPOT", 3600, forecast=True)
        self.fail = set()

    def request(self, path, method="GET", body=None):
        if method == "GET":
            return {"zones": [A, B] if path == "/regions/asia-east1" else []}
        zone = body["distributionPolicy"]["zones"][0]["zone"].split("/")[-1]
        if zone in self.fail:
            raise TimeoutError("slow region")
        return {"recommendations": [shard(zone, score=0 if zone == A else 0.9)]}

    def plan(self, zones=(A, B), **changes):
        req = replace(self.req, **changes)
        report = ca.plan(self.cloud, req, regions=REGIONS, offered=set(zones))
        return {row["zone"]: row for row in report["ranked"]}

    def test_sibling_failure_preserves_zero_score_and_original_expiry(self):
        self.fail.add(B)
        self.assertIsNone(self.plan()[B]["obtainability"])
        self.fail.clear()
        self.call.reset_mock()
        self.clock.time.return_value += 10
        result = self.plan(seconds=7200)
        self.call.assert_called_once()
        self.assertTrue(result[A]["advice_cached"])
        self.assertEqual(result[A]["checked_at"], 1000)
        self.assertEqual(result[A]["obtainability"], 0)
        self.assertEqual(result[A]["estimated_spot_seconds"], 3600)
        self.assertNotIn("advice_cached", result[B])
        self.clock.time.return_value = 1000 + ca.ADVICE_TTL
        result = self.plan()
        self.assertNotIn("advice_cached", result[A])
        self.assertTrue(result[B]["advice_cached"])
        self.assertEqual(result[B]["checked_at"], 1010)

    def test_refresh_removes_prior_scores_even_if_the_new_call_fails(self):
        self.plan()
        self.fail.add(A)
        self.assertIsNone(self.plan(refresh=True, forecast=False)[A]["obtainability"])
        self.fail.clear()
        self.assertNotIn("advice_cached", self.plan()[A])

    def test_network_and_inventory_remain_authoritative(self):
        self.plan()
        self.call.reset_mock()
        self.assertEqual(set(self.plan([A])), {A})
        self.call.assert_not_called()
        self.route.side_effect = ApiError(403, "access denied")
        with self.assertRaisesRegex(ApiError, "access denied"):
            self.plan()

    def test_refresh_launch_and_other_principals_bypass_cache(self):
        self.plan()
        for changes in ({"refresh": True}, {"forecast": False}, {"kind": "cpu"}):
            self.assertNotIn("advice_cached", self.plan(**changes)[A])
        self.cloud.account = "bob@example.org"
        self.assertNotIn("advice_cached", self.plan()[A])

    def test_unsafe_invalid_or_future_observations_are_ignored(self):
        self.plan()
        path, = self.root.iterdir()
        self.assertEqual(path.stat().st_mode & 0o077, 0)
        doc = json.loads(path.read_bytes())
        doc["scores"][A][1] = 1
        path.write_text(json.dumps(doc))
        self.assertNotIn("advice_cached", self.plan()[A])
        path.chmod(0o644)
        self.assertNotIn("advice_cached", self.plan()[A])
        self.clock.time.return_value = 999
        self.assertNotIn("advice_cached", self.plan()[A])
        self.root.chmod(0o755)
        self.assertNotIn("advice_cached", self.plan()[A])
