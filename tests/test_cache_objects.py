"""Offline checks at the regional GCS JSON API boundary."""

import base64
import hashlib
import io
import unittest
import urllib.error
from email.message import Message
from unittest.mock import Mock, patch
from urllib.parse import parse_qs, urlsplit

from vp.cache_objects import Conflict, Objects
from vp.cloud import ApiError

BUCKET = "vp-runtime-" + "a" * 40
REGIONAL = "vp-runtime-" + "b" * 40
KEY = "c" * 64
TOKEN = "d" * 32
CONTROL = f"control/{KEY}.json"
CANDIDATE = f"candidate/{TOKEN}.tar.zst"
MANIFEST = f"committed/{KEY}/{TOKEN}.json"
PAYLOAD = f"committed/{KEY}/{TOKEN}.tar.zst"


def metadata(name, bucket=BUCKET):
    return {
        "name": name,
        "bucket": bucket,
        "size": "2",
        "generation": "17",
        "crc32c": "KXvQqg==",
        "md5Hash": "mZFLkyvTelC5g8XnyQrpOw==",  # {}
    }


def completed():
    return {
        "done": True,
        "objectSize": "2",
        "totalBytesRewritten": "2",
        "resource": metadata(PAYLOAD, REGIONAL),
    }


class CacheObjectsTest(unittest.TestCase):
    def setUp(self):
        self.cloud = Mock(token="test")
        self.objects = Objects(self.cloud)
        self.open = self.enterContext(
            patch("vp.cache_objects._opener")
        ).return_value.open

    def test_pinned_manifest_needs_one_read_and_both_checksums(self):
        response = self.open.return_value.__enter__.return_value
        response.status = 200
        response.read.return_value = b"{}"
        headers = response.headers = Message()
        headers["Content-Length"] = "2"
        headers["x-goog-generation"] = "17"
        md5 = "md5=mZFLkyvTelC5g8XnyQrpOw=="
        crc = "crc32c=KXvQqg=="
        headers["x-goog-hash"] = crc + ", " + md5
        self.assertEqual(self.objects.read_pinned(BUCKET, MANIFEST, "17"), ({}, "17"))
        self.cloud.call.assert_not_called()
        self.open.assert_called_once()
        self.assertTrue(
            self.open.call_args.args[0].full_url.endswith(
                "?alt=media&ifGenerationMatch=17"
            )
        )
        response.read.assert_called_once_with(65537)

        for key, bad in (
            ("Content-Length", "3"),
            ("Content-Encoding", "gzip"),
            ("x-goog-generation", "18"),
            ("x-goog-hash", md5),
            ("x-goog-hash", crc),
            ("x-goog-hash", crc + ",md5=AAAAAAAAAAAAAAAAAAAAAA=="),
            ("x-goog-hash", md5 + ",crc32c=AAAAAA=="),
        ):
            with self.subTest(key=key, bad=bad), self.assertRaises(ValueError):
                response.headers = Message()
                for field, value in headers.items():
                    if field != key:
                        response.headers[field] = value
                response.headers[key] = bad
                self.objects.read_pinned(BUCKET, MANIFEST, "17")

    def test_pinned_read_rejects_mutable_names_and_changed_generations(self):
        for name, generation in ((CONTROL, "17"), (MANIFEST, "0"), (PAYLOAD, "17")):
            with self.assertRaises(ValueError):
                self.objects.read_pinned(BUCKET, name, generation)
        self.open.assert_not_called()
        for code in (404, 412):
            self.open.side_effect = urllib.error.HTTPError(
                "url", code, "changed", None, None
            )
            with self.assertRaises(ApiError):
                self.objects.read_pinned(BUCKET, MANIFEST, "17")

    def test_only_a_missing_object_is_a_miss(self):
        self.cloud.call.side_effect = [
            ApiError(404, "missing"),
            ApiError(403, "denied"),
            TimeoutError(),
            None,
        ]
        self.assertEqual(self.objects.read(BUCKET, CONTROL), (None, "0"))
        self.cloud.call.assert_called_once_with(
            f"https://storage.googleapis.com/storage/v1/b/{BUCKET}/o/control%2F{KEY}.json",
        )
        with self.assertRaises(ApiError):
            self.objects.read(BUCKET, CONTROL)
        with self.assertRaises(TimeoutError):
            self.objects.read(BUCKET, CONTROL)
        with self.assertRaisesRegex(ValueError, "metadata"):
            self.objects.read(BUCKET, CONTROL)
        self.open.assert_not_called()

    def test_read_pins_version_and_limits_bytes(self):
        self.cloud.call.return_value = metadata(MANIFEST)
        response = self.open.return_value.__enter__.return_value
        response.read.return_value = b"{}"
        self.assertEqual(self.objects.read(BUCKET, MANIFEST), ({}, "17"))
        response.read.assert_called_once_with(65537)
        request = self.open.call_args.args[0]
        self.assertTrue(request.full_url.endswith("?alt=media&ifGenerationMatch=17"))
        self.assertEqual(request.get_header("Authorization"), "Bearer test")
        for data in [b"[]", b"{} "]:
            response.read.return_value = data
            with self.assertRaisesRegex(ValueError, "checksum"):
                self.objects.read(BUCKET, MANIFEST)

    def test_invalid_control_records_fail_even_with_matching_checksum(self):
        for data in (b"[]", b'{"expires": NaN}', b'{"owner": "a", "owner": "b"}'):
            digest = hashlib.md5(data, usedforsecurity=False).digest()
            self.cloud.call.return_value = metadata(CONTROL) | {
                "size": str(len(data)),
                "md5Hash": base64.b64encode(digest).decode(),
            }
            self.open.return_value = io.BytesIO(data)
            with self.assertRaises(ValueError):
                self.objects.read(BUCKET, CONTROL)

    def test_lease_changed_between_stat_and_read(self):
        self.cloud.call.side_effect = [
            metadata(CONTROL),
            metadata(CONTROL) | {"generation": "18"},
        ]
        self.open.side_effect = [
            urllib.error.HTTPError("url", 412, "changed", None, None),
            io.BytesIO(b"{}"),
        ]
        self.assertEqual(self.objects.read(BUCKET, CONTROL), ({}, "18"))
        self.assertTrue(
            self.open.call_args.args[0].full_url.endswith("ifGenerationMatch=18")
        )

    def test_reject_payloads_oversized_records_and_bad_paths_before_download(self):
        for name in [
            PAYLOAD,
            CANDIDATE,
            f"candidate/{TOKEN}.json",
            "control/../x.json",
            CONTROL + "?alt=media",
        ]:
            with self.assertRaises(ValueError):
                self.objects.read(BUCKET, name)
        with self.assertRaises(ValueError):
            self.objects.stat("other", PAYLOAD)
        self.cloud.call.assert_not_called()
        for change in [
            {"size": "65537"},
            {"generation": "0"},
            {"contentEncoding": "gzip"},
            {"bucket": REGIONAL},
        ]:
            self.cloud.call.return_value = metadata(CONTROL) | change
            with self.assertRaises(ValueError):
                self.objects.read(BUCKET, CONTROL)
        self.open.assert_not_called()

    def test_compare_and_swap_and_publish_once(self):
        for name, generation in [(CONTROL, "0"), (CONTROL, "9"), (MANIFEST, "0")]:
            self.cloud.call.return_value = metadata(name)
            self.assertEqual(self.objects.write(BUCKET, name, {}, generation), "17")
            url, method, body = self.cloud.call.call_args.args
            self.assertEqual((method, body), ("POST", {}))
            self.assertEqual(urlsplit(url).path, f"/upload/storage/v1/b/{BUCKET}/o")
            self.assertEqual(
                parse_qs(urlsplit(url).query),
                {
                    "ifGenerationMatch": [generation],
                    "uploadType": ["media"],
                    "name": [name],
                },
            )

    def test_invalid_writes_never_reach_gcs(self):
        for name, generation in [
            (CONTROL, ""),
            (CONTROL, "00"),
            (MANIFEST, "1"),
            (PAYLOAD, "0"),
            (CANDIDATE, "0"),
        ]:
            with self.assertRaises(ValueError):
                self.objects.write(BUCKET, name, {}, generation)
        with self.assertRaises(ValueError):
            self.objects.write(BUCKET, CONTROL, {"value": "a" * 65536}, "0")
        self.cloud.call.assert_not_called()

    def test_conflict_is_not_a_retry(self):
        self.cloud.call.side_effect = [
            ApiError(412, "occupied"),
            ApiError(403, "denied"),
        ]
        with self.assertRaises(Conflict):
            self.objects.write(BUCKET, CONTROL, {}, "0")
        with self.assertRaises(ApiError):
            self.objects.write(BUCKET, CONTROL, {}, "0")
        self.assertEqual(self.cloud.call.call_count, 2)

    def test_rewrite_only_accepts_pinned_payloads_into_committed_storage(self):
        for source, generation, target in [
            (CONTROL, "17", PAYLOAD),
            (CANDIDATE, "0", PAYLOAD),
            (CANDIDATE, "17", MANIFEST),
            (PAYLOAD, "17", CANDIDATE),
            (PAYLOAD, "17", CONTROL),
        ]:
            with self.assertRaises(ValueError):
                self.objects.copy(BUCKET, source, generation, REGIONAL, target)
        self.cloud.call.assert_not_called()

    def test_continue_a_regional_rewrite_with_all_preconditions(self):
        self.cloud.call.side_effect = [
            metadata(PAYLOAD),
            {"done": False, "objectSize": "2", "rewriteToken": "a+b&c"},
            completed(),
        ]
        self.assertEqual(
            self.objects.copy(BUCKET, PAYLOAD, "17", REGIONAL, PAYLOAD),
            metadata(PAYLOAD, REGIONAL),
        )
        stat, first, second = self.cloud.call.call_args_list
        self.assertTrue(stat.args[0].endswith("?generation=17"))
        for call in [first, second]:
            url, method = call.args
            self.assertEqual(method, "POST")
            self.assertEqual(
                urlsplit(url).path,
                f"/storage/v1/b/{BUCKET}/o/committed%2F{KEY}%2F{TOKEN}.tar.zst"
                f"/rewriteTo/b/{REGIONAL}/o/committed%2F{KEY}%2F{TOKEN}.tar.zst",
            )
            query = {
                "sourceGeneration": ["17"],
                "ifSourceGenerationMatch": ["17"],
                "ifGenerationMatch": ["0"],
            }
            if call == second:
                query["rewriteToken"] = ["a+b&c"]
            self.assertEqual(parse_qs(urlsplit(url).query), query)
        self.open.assert_not_called()

    def test_copy_refuses_corrupt_results_and_continuation_loops(self):
        loop = {"done": False, "objectSize": "2", "rewriteToken": "again"}
        for calls in [
            [metadata(CANDIDATE) | {"generation": "18"}],
            [metadata(CANDIDATE), loop, loop],
            [metadata(CANDIDATE), completed() | {"totalBytesRewritten": "1"}],
            [
                metadata(CANDIDATE),
                completed()
                | {"resource": metadata(PAYLOAD, REGIONAL) | {"crc32c": "AAAAAA=="}},
            ],
        ]:
            self.cloud.call.side_effect = calls
            with self.assertRaises(ValueError):
                self.objects.copy(BUCKET, CANDIDATE, "17", REGIONAL, PAYLOAD)
        self.open.assert_not_called()

    def test_existing_copy_requires_independent_verification(self):
        for change, error in [({}, Conflict), ({"size": "3"}, ValueError)]:
            self.cloud.call.side_effect = [
                metadata(CANDIDATE),
                ApiError(412, "occupied"),
                metadata(PAYLOAD, REGIONAL) | change,
            ]
            with self.assertRaises(error):
                self.objects.copy(BUCKET, CANDIDATE, "17", REGIONAL, PAYLOAD)
        self.open.assert_not_called()
