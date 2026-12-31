"""Offline GCS boundary checks for RC-05."""

import base64
import hashlib
import json
import unittest
import urllib.error
from unittest.mock import Mock, patch
from urllib.parse import parse_qs, urlsplit

from tests.test_cache_objects import media
from vp.cache_objects import Conflict, Objects
from vp.cloud import ApiError

BUCKET = "vp-runtime-" + "a" * 40
KEY = "b" * 64
TOKEN = "c" * 32
MANIFEST = f"committed/{KEY}/{TOKEN}.json"
PAYLOAD = f"committed/{KEY}/{TOKEN}.tar.zst"
CANDIDATE = f"candidate/{TOKEN}.tar.zst"
STATE = "control/retention.json"
RECEIPT = f"control/receipts/{TOKEN}.json"


def metadata(name, data=b"{}"):
    return {
        "bucket": BUCKET,
        "name": name,
        "size": str(len(data)),
        "generation": "17",
        "crc32c": "KXvQqg==",
        "md5Hash": base64.b64encode(
            hashlib.md5(data, usedforsecurity=False).digest()
        ).decode(),
    }


class RetentionObjectsTest(unittest.TestCase):
    def setUp(self):
        self.cloud = Mock(token="test")
        self.objects = Objects(self.cloud)

    def test_delete_checks_live_generation_and_reports_absence(self):
        self.cloud.call.side_effect = [None, ApiError(404, "absent")]
        self.assertIs(self.objects.delete(BUCKET, MANIFEST, "17"), True)
        self.assertIs(self.objects.delete(BUCKET, PAYLOAD, "18"), False)
        for call, suffix, generation in zip(
            self.cloud.call.call_args_list,
            ("json", "tar.zst"),
            ("17", "18"),
            strict=True,
        ):
            self.assertEqual(
                call.args,
                (
                    (
                        f"https://storage.googleapis.com/storage/v1/b/{BUCKET}/o/"
                        f"committed%2F{KEY}%2F{TOKEN}.{suffix}?ifGenerationMatch={generation}"
                    ),
                    "DELETE",
                ),
            )

    def test_no_unconditional_or_out_of_scope_delete(self):
        for generation in ("0", None, 17, "01", "17&other=x"):
            with self.assertRaises(ValueError):
                self.objects.delete(BUCKET, MANIFEST, generation)
        for name in (
            STATE,
            RECEIPT,
            CANDIDATE,
            f"control/{KEY}.json",
            MANIFEST + "/../other",
        ):
            with self.assertRaises(ValueError):
                self.objects.delete(BUCKET, name, "17")
        with self.assertRaises(ValueError):
            self.objects.delete("other", MANIFEST, "17")
        self.cloud.call.assert_not_called()

    def test_delete_errors_are_never_retried(self):
        self.cloud.call.side_effect = [
            ApiError(412, "changed"),
            ApiError(403, "denied"),
            TimeoutError(),
            {},
        ]
        for error in (Conflict, ApiError, TimeoutError, ValueError):
            with self.assertRaises(error):
                self.objects.delete(BUCKET, PAYLOAD, "17")
        self.assertEqual(self.cloud.call.call_count, 4)

    def test_inventory_pages_and_empty_prefix(self):
        self.cloud.call.side_effect = [
            {"items": [metadata(MANIFEST)], "nextPageToken": "+a&b"},
            {"items": [metadata(PAYLOAD)]},
            {"kind": "storage#objects"},
            {"items": [metadata(CANDIDATE)]},
        ]
        self.assertEqual(
            self.objects.inventory(BUCKET, "committed/"),
            {MANIFEST: metadata(MANIFEST), PAYLOAD: metadata(PAYLOAD)},
        )
        self.assertEqual(self.objects.inventory(BUCKET, "candidate/"), {})
        self.assertEqual(
            self.objects.inventory(BUCKET, "candidate/"),
            {CANDIDATE: metadata(CANDIDATE)},
        )
        for call, expected in zip(
            self.cloud.call.call_args_list,
            [
                {"prefix": ["committed/"]},
                {"prefix": ["committed/"], "pageToken": ["+a&b"]},
                {"prefix": ["candidate/"]},
                {"prefix": ["candidate/"]},
            ],
            strict=True,
        ):
            url = urlsplit(call.args[0])
            self.assertEqual(url.path, f"/storage/v1/b/{BUCKET}/o")
            self.assertEqual(parse_qs(url.query), expected)

    def test_inventory_rejects_unknown_and_partial_results(self):
        for bucket, prefix in (
            ("other", "candidate/"),
            (BUCKET, "control/"),
            (BUCKET, ""),
        ):
            with self.assertRaises(ValueError):
                self.objects.inventory(bucket, prefix)
        self.cloud.call.assert_not_called()
        first = {"items": [metadata(MANIFEST)], "nextPageToken": "again"}
        for page in (
            None,
            {},
            {"kind": "wrong"},
            {"items": {}},
            {"items": [], "prefixes": ["hidden/"]},
            *(
                {"items": [], "nextPageToken": token}
                for token in ("again", "", None, 1)
            ),
            *(
                {"items": [item]}
                for item in (
                    None,
                    metadata(MANIFEST),
                    metadata(CANDIDATE),
                    metadata("committed/unknown"),
                    metadata(PAYLOAD) | {"bucket": "other"},
                    metadata(PAYLOAD) | {"generation": "0"},
                    metadata(PAYLOAD) | {"crc32c": "bad"},
                )
            ),
        ):
            with self.subTest(page=page), self.assertRaises(ValueError):
                self.cloud.call.side_effect = [first, page]
                self.objects.inventory(BUCKET, "committed/")
        self.cloud.call.side_effect = [first, ApiError(403, "denied")]
        with self.assertRaises(ApiError):
            self.objects.inventory(BUCKET, "committed/")

    @patch("vp.cache_objects._opener")
    def test_retention_cas_and_immutable_receipt(self, opener):
        large = {"references": "x" * 65536}
        for name, value, generation in [
            (STATE, {}, "0"),
            (STATE, large, "11"),
            (RECEIPT, {}, "0"),
        ]:
            data = json.dumps(value).encode()
            self.cloud.call.return_value = metadata(name, data)
            self.assertEqual(self.objects.write(BUCKET, name, value, generation), "17")
            query = parse_qs(urlsplit(self.cloud.call.call_args.args[0]).query)
            self.assertEqual(query["ifGenerationMatch"], [generation])
            self.assertEqual(query["name"], [name])
            opener.return_value.open.return_value = media(data)
            self.assertEqual(self.objects.read(BUCKET, name), (value, "17"))
        opener.return_value.open.side_effect = urllib.error.HTTPError(
            "url", 412, "changed", None, None
        )
        with self.assertRaises(ApiError):
            self.objects.read(BUCKET, RECEIPT)
        self.cloud.call.reset_mock()
        for name, generation in (
            (RECEIPT, "17"),
            (STATE, ""),
            ("control/receipts/x.json", "0"),
        ):
            with self.assertRaises(ValueError):
                self.objects.write(BUCKET, name, {}, generation)
        for name in (RECEIPT, MANIFEST, f"control/{KEY}.json", STATE):
            size = 4 * 1024 * 1024 if name == STATE else 65536
            with self.assertRaises(ValueError):
                self.objects.write(BUCKET, name, {"data": "x" * size}, "0")
        self.cloud.call.assert_not_called()
