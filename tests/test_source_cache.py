"""Exercise offline source staging without Google credentials or network access."""

import base64
import hashlib
import io
import json
import os
import subprocess
import sys
import tempfile
import unittest
from dataclasses import replace
from pathlib import Path
from unittest.mock import Mock, patch
from urllib.error import HTTPError
from urllib.parse import parse_qs, unquote, urlsplit

from vp import source_cache, worker
from vp.cloud import ApiError


def response(data, generation="423"):
    stream = io.BytesIO(data)
    stream.status = 200
    stream.headers = {"x-goog-generation": generation}
    return stream


class SourceCacheTest(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.enterContext(
            patch.dict(
                os.environ,
                {
                    "GIT_CONFIG_GLOBAL": os.devnull,
                    "GIT_CONFIG_NOSYSTEM": "1",
                    "GIT_ALLOW_PROTOCOL": "file",
                },
            )
        )
        self.enterContext(patch.object(Path, "home", return_value=self.root))
        self.source = worker.Source(
            "demo",
            "main",
            "1" * 40,
            "git@example.org:alice/demo.git",
            self.root / "source.bundle",
            {},
        )
        self.data = b"private source bytes"
        self.source.bundle.write_bytes(self.data)
        self.target = self.root / "download"
        self.cloud = Mock(
            project="demo",
            account="user",
            service_account="worker",
            token="launcher-secret",
            context=None,
        )
        self.cloud.call.side_effect = self.lookup
        self.client = self.enterContext(
            patch.object(source_cache, "_opener")
        ).return_value
        self.client.open.side_effect = self.upload
        self.objects = {}

    def lookup(self, url, *, missing=False):
        if url.startswith("https://cloudresourcemanager.googleapis.com/"):
            return {"projectNumber": "123"}
        bucket = "https://storage.googleapis.com/storage/v1/b/private-cache"
        if url == bucket:
            return {
                "name": "private-cache",
                "projectNumber": "123",
                "iamConfiguration": {
                    "uniformBucketLevelAccess": {"enabled": True},
                    "publicAccessPrevention": "enforced",
                },
            }
        self.assertTrue(url.startswith(bucket + "/o/"))
        name = unquote(url.split("/o/")[1])
        return self.objects.get(name) if missing else self.objects[name]

    def upload(self, request, timeout):
        url = urlsplit(request.full_url)
        self.assertEqual(url.netloc, "storage.googleapis.com")
        self.assertEqual(url.path, "/upload/storage/v1/b/private-cache/o")
        self.assertEqual(request.get_method(), "POST")
        self.assertEqual(request.get_header("Authorization"), "Bearer launcher-secret")
        query = parse_qs(url.query)
        self.assertEqual(query["ifGenerationMatch"], ["0"])
        name = query["name"][0]
        data = request.data.read()
        self.assertEqual(data, self.source.bundle.read_bytes())
        checksum = base64.b64encode(
            hashlib.md5(data, usedforsecurity=False).digest()
        ).decode()
        self.assertEqual(request.get_header("Content-md5"), checksum)
        self.objects[name] = {
            "bucket": "private-cache",
            "name": name,
            "generation": "423",
            "size": str(len(data)),
            "md5Hash": checksum,
        }
        return response(json.dumps(self.objects[name]).encode())

    def stage(self, source=None):
        return source_cache.stage(self.cloud, source or self.source, "private-cache")

    def fetch(self, desc, data, generation="423"):
        self.client.open.reset_mock()
        self.client.open.side_effect = [
            response(b'{"access_token":"attached"}'),
            response(data, generation),
        ]
        source_cache.download(desc, self.target)

    def test_real_bundle_hit_and_checkout(self):
        repo = self.root / "source"
        self.source.bundle.unlink()

        def git(*args):
            return subprocess.check_output(
                ["git", "-C", self.root, *args], text=True
            ).strip()

        git("init", "-q", "-b", "main", repo)
        git(
            "-C",
            repo,
            "-c",
            "user.name=VP",
            "-c",
            "user.email=a@example.org",
            "commit",
            "-qm",
            "test",
            "--allow-empty",
        )
        source = replace(self.source, revision=git("-C", repo, "rev-parse", "HEAD"))
        desc = self.stage(source)
        self.assertEqual(desc, self.stage(source))
        self.client.open.assert_called_once()
        encoded = json.dumps(desc)
        self.assertLess(len(encoded), 512)
        for private in ("alice", "launcher-secret", str(self.root)):
            self.assertNotIn(private, encoded)
        self.fetch(json.loads(encoded), source.bundle.read_bytes())
        metadata, media = (call.args[0] for call in self.client.open.call_args_list)
        self.assertEqual(metadata.host, "metadata.google.internal")
        self.assertEqual(metadata.get_header("Metadata-flavor"), "Google")
        self.assertFalse(metadata.has_header("Authorization"))
        self.assertEqual(media.get_header("Authorization"), "Bearer attached")
        self.assertEqual(media.host, "storage.googleapis.com")
        self.assertEqual(
            parse_qs(urlsplit(media.full_url).query),
            {"alt": ["media"], "generation": ["423"]},
        )
        self.assertEqual(self.target.stat().st_mode & 0o777, 0o600)
        git("clone", "-q", "-b", "main", self.target, "checkout")
        self.assertEqual(git("-C", "checkout", "rev-parse", "HEAD"), source.revision)

    def test_local_pin_avoids_repacking_only_the_same_generation(self):
        descriptor = self.stage()
        self.source.bundle.unlink()
        with patch.object(worker, "ensure_source_bundle", side_effect=RuntimeError("repack")):
            self.assertEqual(self.stage(), descriptor)
            self.objects[descriptor["object"]]["generation"] = "424"
            with self.assertRaisesRegex(RuntimeError, "repack"):
                self.stage()

    def test_namespace_and_content_isolation(self):
        keys = {self.stage()["object"]}
        keys.add(
            self.stage(replace(self.source, origin="git@example.org:bob/demo.git"))[
                "object"
            ]
        )
        self.cloud.account = "another"
        keys.add(self.stage()["object"])
        self.source.bundle.write_bytes(b"other")
        keys.add(self.stage()["object"])
        self.assertEqual(len(keys), 4)

    def test_originless_checkouts_do_not_share_a_namespace(self):
        source = replace(self.source, origin="")
        with patch.object(worker, "_config", side_effect=["/a/demo", "/b/demo"]):
            self.assertNotEqual(
                self.stage(source)["object"], self.stage(source)["object"]
            )

    def test_worker_read_denied(self):
        desc = self.stage()
        self.client.open.side_effect = [
            response(b'{"access_token":"attached"}'),
            HTTPError("url", 403, "denied", {}, None),
        ]
        with self.assertRaisesRegex(RuntimeError, "storage.objects.get"):
            source_cache.download(desc, self.target)
        self.assertFalse(self.target.exists())

    def test_race_rechecks_winner_and_ignores_custom_hash(self):
        def race(request, timeout):
            self.upload(request, timeout).close()
            raise HTTPError(request.full_url, 412, "exists", {}, None)

        self.client.open.side_effect = race
        desc = self.stage()
        obj = self.objects[desc["object"]]
        obj["metadata"] = {"sha256": "0" * 64}
        self.assertEqual(self.stage()["sha256"], hashlib.sha256(self.data).hexdigest())
        for key in (
            "generation",
            "size",
            "name",
            "bucket",
            "md5Hash",
            "contentEncoding",
        ):
            with (
                self.subTest(key=key),
                patch.dict(obj, {key: "bad"}),
                self.assertRaises(ValueError),
            ):
                self.stage()
        self.client.open.assert_called_once()

    def test_permissions_and_foreign_bucket(self):
        self.client.open.side_effect = HTTPError("url", 403, "denied", {}, None)
        with self.assertRaisesRegex(RuntimeError, "storage.objects.create"):
            self.stage()

        def denied(url, **kwargs):
            if "/o/" in url:
                raise ApiError(403, "denied")
            return self.lookup(url, **kwargs)

        self.cloud.call.side_effect = denied
        with self.assertRaisesRegex(RuntimeError, "storage.objects.get"):
            self.stage()
        self.cloud.call.side_effect = [
            {"projectNumber": "456"},
            {"projectNumber": "123"},
        ]
        with self.assertRaisesRegex(ValueError, "foreign"):
            self.stage()
        self.client.open.assert_called_once()

    def test_reject_bad_descriptor_before_credentials(self):
        desc = self.stage()
        self.client.open.reset_mock()
        for key, value in (
            ("size", True),
            ("generation", "1&alt=json"),
            ("bucket", "../other"),
            ("object", "vp/recovery/file"),
            ("sha256", "0" * 64),
            ("url", "https://example.org"),
        ):
            with self.subTest(key=key), self.assertRaises(ValueError):
                source_cache.download({**desc, key: value}, self.target)
        self.client.open.assert_not_called()

    def test_failed_verification_never_publishes(self):
        desc = self.stage()
        self.target.write_bytes(b"previous")
        before = set(self.root.iterdir())
        for data, generation in (
            (self.data, "424"),
            (self.data[:-1], "423"),
            (self.data + b"!", "423"),
            (self.data.upper(), "423"),
        ):
            with (
                self.subTest(data=data, generation=generation),
                self.assertRaises(ValueError),
            ):
                self.fetch(desc, data, generation)
            self.assertEqual(self.target.read_bytes(), b"previous")
            self.assertEqual(set(self.root.iterdir()), before)

    def test_isolated_cli_rejects_invalid_input(self):
        path = self.root / "source.json"
        path.write_text("{}")
        result = subprocess.run(
            [sys.executable, "-IB", source_cache.__file__, path, self.target],
            cwd=self.root,
            check=False,
            capture_output=True,
        )
        self.assertNotEqual(result.returncode, 0)
        self.assertIn(b"Invalid source cache descriptor", result.stderr)
        self.assertFalse(self.target.exists())
