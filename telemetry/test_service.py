"""Exercise the HTTP service and transaction without any cloud calls."""

import unittest
from unittest.mock import Mock, patch

from google.cloud import firestore

with (
    patch.object(firestore, "Client"),
    patch.object(firestore, "transactional", lambda f: f),
):
    from telemetry import main


class Service(unittest.TestCase):
    def setUp(self):
        main.limits.clear()
        self.client = main.app.test_client()
        self.path = "/v1/us-east4"
        doc = Mock()
        main.db.collection.return_value.document.return_value = doc
        self.routes = {}
        doc.get.return_value.to_dict.side_effect = lambda: self.routes.copy()
        main.db.transaction.return_value.set.side_effect = lambda _, routes: (
            self.routes.update(routes)
        )

    def test_aggregate_ages_and_expires(self):
        with patch.object(main.time, "time", return_value=0) as clock:
            for t, ms in [(0, 100), (604800, 40), (604800, 60)]:
                self.assertEqual(self.client.get(self.path).json, {})
                clock.return_value = t
                response = self.client.post(
                    self.path, json={"region": "us-west4", "ms": ms}
                )
                self.assertEqual(response.status_code, 204)
            self.assertEqual(self.client.get(self.path).json, {"us-west4": 60})
            clock.return_value += 30 * 86400
            self.assertEqual(self.client.get(self.path).json, {})

    @patch.object(main.time, "monotonic", return_value=0)
    def test_rate_limited_before_storage(self, clock):
        data = {"region": "us-west4", "ms": 45}
        for _ in range(6):
            self.assertEqual(self.client.post(self.path, json=data).status_code, 204)
        self.assertEqual(self.client.post(self.path, json=data).status_code, 429)
        self.assertEqual(self.routes["us-west4"]["count"], 6)
        clock.return_value = 60
        self.assertEqual(self.client.post(self.path, json=data).status_code, 204)

    def test_reject_extra_fields_and_invalid_routes(self):
        for extra in [{"user": "x"}, {"region": "unknown"}, {"ms": True}, {"ms": 2001}]:
            data = {"region": "us-west4", "ms": 100, **extra}
            self.assertEqual(self.client.post(self.path, json=data).status_code, 400)
        self.assertEqual(self.client.get("/v1/unknown").status_code, 404)
        self.assertFalse(self.routes)
