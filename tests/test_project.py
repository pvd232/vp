"""No cloud access. Exercise the private storage and worker access boundaries."""

import contextlib
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

from vp import project as p
from vp.cloud import ApiError

CLOUD_PROJECT = "lab-project"
STORE = {
    "name": "my-bucket",
    "projectNumber": "456",
    "location": "US",
    "iamConfiguration": {
        "publicAccessPrevention": "enforced",
        "uniformBucketLevelAccess": {"enabled": True},
    },
}


class ProjectTests(unittest.TestCase):
    def test_readable_foreign_recovery_bucket(self):
        cloud = Mock(service_account=None)
        cloud.call.side_effect = [STORE, {"projectNumber": "999"}]
        with self.assertRaisesRegex(ValueError, "foreign bucket"):
            p.check_recovery_bucket(cloud, STORE["name"])

    def test_worker_cannot_create_recovery_objects(self):
        cloud = Mock()
        cloud.call.side_effect = [STORE, {"permissions": ["storage.buckets.get"]}]
        with (
            patch.object(p.metadata, "worker_project_number", return_value="456"),
            self.assertRaisesRegex(RuntimeError, "storage.objects.create"),
        ):
            p.check_recovery_bucket(cloud, STORE["name"], worker=True)

    def test_rejects_ambiguous_bucket_references_before_lookup(self):
        cloud = Mock()
        for value in (
            None,
            3,
            "ab",
            "gs://private",
            "path/to/bucket",
            "another?project=x",
            "x" * 64,
        ):
            self.assertFalse(p.valid_bucket_name(value))
            with self.assertRaises(ValueError):
                p.bucket(cloud, value)
        cloud.call.assert_not_called()
        self.assertTrue(p.valid_bucket_name("private-abc_123"))
        with self.assertRaises(ValueError):
            p.verify_bucket("my-bucket", dict(STORE, projectNumber=None), None)

    def test_missing_bucket_is_created_and_rechecked(self):
        c = Mock(project=CLOUD_PROJECT)
        c.call.side_effect = [{"projectNumber": "456"}, None, {}, STORE]
        self.assertEqual(p.bucket(c, "my-bucket"), STORE)
        url, method, body = c.call.call_args_list[2].args
        self.assertIn("?project=" + CLOUD_PROJECT, url)
        self.assertEqual(method, "POST")
        self.assertEqual(body["iamConfiguration"], STORE["iamConfiguration"])
        self.assertEqual(body["softDeletePolicy"]["retentionDurationSeconds"], "604800")
        c.call.assert_called_with(p.STORAGE + "/my-bucket")

    def test_existing_bucket_never_mutated(self):
        for info in (
            STORE,
            {**STORE, "projectNumber": "987"},
            {**STORE, "iamConfiguration": {}},
            {
                **STORE,
                "iamConfiguration": {
                    **STORE["iamConfiguration"],
                    "publicAccessPrevention": "inherited",
                },
            },
        ):
            c = Mock(project=CLOUD_PROJECT)
            c.call.side_effect = [{"projectNumber": "456"}, info]
            with (
                self.subTest(info=info),
                (
                    contextlib.nullcontext()
                    if info == STORE
                    else self.assertRaises(ValueError)
                ),
            ):
                p.bucket(c, "my-bucket")
            self.assertEqual(c.call.call_count, 2)

    def test_access_denied_is_not_a_missing_bucket(self):
        c = Mock(project=CLOUD_PROJECT)
        c.call.side_effect = [{"projectNumber": "456"}, ApiError(403, "no access")]
        with self.assertRaises(ApiError):
            p.bucket(c, "my-bucket")
        self.assertEqual(c.call.call_count, 2)

    def test_uv_verification_failure_stops_before_extraction(self):
        # Stub network and checksum commands, and mark any attempt to use the archive.
        command = """
            curl() { return 0; }
            sha256sum() { cat >/dev/null; return 7; }
            tar() { touch extracted; }
            install() { touch installed; }
            source "$1" "$2"
        """
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            result = subprocess.run(
                [
                    "bash",
                    "-c",
                    command,
                    "verify",
                    p.SCRIPTS / "install_uv.sh",
                    root / "uv",
                ],
                cwd=root,
                check=False,
            )
            self.assertEqual(result.returncode, 7)
            self.assertEqual(list(root.iterdir()), [])

    def test_ssh_route_scopes_account_and_project(self):
        cloud = Mock(project=CLOUD_PROJECT, account="owner@example.org")
        ssh, flags = p.ssh_route(cloud, {"name": "worker", "zone": "us-west1-a"})
        self.assertIn("--project=lab-project", ssh)
        self.assertIn("--account=owner@example.org", ssh)
        self.assertIn("--tunnel-through-iap", ssh)
        self.assertIn("-a", flags)
