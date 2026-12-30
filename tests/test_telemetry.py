import io
import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from vp import locations, telemetry


class Telemetry(unittest.TestCase):
    def setUp(self):
        self.enterContext(patch.dict(os.environ, VP_TELEMETRY="1"))
        self.origin = locations.REGIONS["us-east4"]
        self.enterContext(patch.object(locations, "origin", return_value=self.origin))
        cache = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(patch.object(telemetry, "CACHE", cache))
        self.send = self.enterContext(patch.object(telemetry, "urlopen"))

    def test_payload_and_cache(self):
        self.send.side_effect = [io.BytesIO(), io.BytesIO(b'{"us-west4":52}')]
        telemetry.publish("us-west4", [45, 51.8, 380])
        self.assertEqual(
            self.send.call_args_list[0].args, (telemetry.ENDPOINT + "/us-east4",)
        )
        self.assertEqual(
            json.loads(self.send.call_args_list[0].kwargs["data"]),
            {"region": "us-west4", "ms": 52},
        )
        telemetry._refresh("us-east4")
        telemetry._refresh("us-east4")
        self.assertEqual(self.send.call_count, 2)
        self.assertEqual(telemetry.estimates(self.origin), {"us-west4": 52})
        self.assertFalse(telemetry.estimates(locations.REGIONS["us-west1"]))

    def test_malformed_results_do_not_replace_estimates(self):
        for reply in (b"broken", b"null", b"[]"):
            self.send.return_value = io.BytesIO(reply)
            telemetry._refresh("us-east4")
            self.assertFalse(telemetry.estimates(self.origin))

    def test_offline_and_disabled(self):
        self.send.side_effect = TimeoutError()
        telemetry.publish("us-west4", [10])
        telemetry._refresh("us-east4")
        self.assertFalse(telemetry.estimates(self.origin))
        self.send.reset_mock()
        with patch.dict(os.environ, VP_TELEMETRY="0"):
            telemetry.refresh()
            telemetry.publish("us-west4", [10])
            self.send.assert_not_called()
