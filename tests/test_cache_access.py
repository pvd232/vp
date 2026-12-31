"""Replay the explicitly reviewed managed-folder boundary without cloud access."""

import unittest
from dataclasses import replace
from threading import Barrier
from unittest.mock import patch
from urllib.parse import parse_qs, unquote, urlsplit

from vp import cache_access, cache_storage, config, project
from vp.cloud import Cloud

PROJECT = "cache-project"
PARENT = "//cloudresourcemanager.googleapis.com/projects/1234"
SCOPE = "a" * 64
ZONE = "asia-east1-b"
POLICY = cache_storage.Policy(
    PROJECT,
    SCOPE,
    "worker@cache-project.iam.gserviceaccount.com",
    "builder@cache-project.iam.gserviceaccount.com",
    "publisher@cache-project.iam.gserviceaccount.com",
    {PARENT: "reviewed"},
    managed_folders=True,
)
NAME = POLICY.bucket(ZONE)
URL = project.STORAGE + "/" + NAME
LAUNCHER = "launcher@example.org"
OBJECTS = {"storage.objects." + op for op in ("create", "get", "update", "delete")}


def binding(role, *accounts):
    return {
        "role": "roles/storage.object" + role,
        "members": ["serviceAccount:" + account for account in accounts],
    }


class Launcher:
    project = PROJECT
    account = LAUNCHER
    service_account = POLICY.worker
    settings = config.Settings(
        project=PROJECT, account=LAUNCHER, service_account=POLICY.worker
    )

    def __init__(self):
        self.info = {
            "projectNumber": "1234",
            "name": NAME,
            "metageneration": "1",
            "location": "ASIA-EAST1",
            "storageClass": "STANDARD",
            "labels": {"managed-by": "vp-runtime", "audience": SCOPE[:40]},
            "iamConfiguration": {
                "uniformBucketLevelAccess": {"enabled": True},
                "publicAccessPrevention": "enforced",
            },
        }
        self.bucket = {"etag": "bucket", "bindings": []}
        self.project_etag = "reviewed"
        self.permissions = ["compute.instances.list"]
        self.folders = ["candidate/", "control/", "committed/"]
        self.version = "first"
        self.bindings = {
            "candidate": [
                binding("Creator", POLICY.builder),
                binding("Viewer", POLICY.publisher),
            ],
            "committed": [
                binding("Viewer", POLICY.worker, POLICY.publisher),
                binding("Creator", POLICY.publisher),
            ],
            "control": [
                {"role": "roles/storage.objectUser", "members": ["user:" + LAUNCHER]}
            ],
        }
        self.grants = {
            (POLICY.builder, "candidate"): ["storage.objects.create"],
            (POLICY.publisher, "candidate"): ["storage.objects.get"],
            (POLICY.publisher, "committed"): [
                "storage.objects.get",
                "storage.objects.create",
            ],
            (POLICY.worker, "committed"): ["storage.objects.get"],
            (LAUNCHER, "control"): sorted(OBJECTS),
        }
        self.tokens = []
        self.calls = []

    def check(self, client, path, method="GET", body=None, *, missing=False):
        url = urlsplit(path)
        area = unquote(url.path.split("/")[-3]).removesuffix("/")
        requested = set(parse_qs(url.query)["permissions"])
        if method != "GET" or area != NAME and not OBJECTS <= requested:
            raise AssertionError(path)
        self.calls.append((client.account, area))
        return {
            "kind": "storage#testIamPermissionsResponse",
            "permissions": self.grants.get((client.account, area), []),
        }

    def call(self, path, method="GET", body=None, *, missing=False):
        if method == "POST" and path.endswith(":generateAccessToken"):
            if body != {
                "scope": ["https://www.googleapis.com/auth/devstorage.read_write"],
                "lifetime": "600s",
            }:
                raise AssertionError("Unexpected credential scope or lifetime")
            self.tokens.append(path.split("/")[-1].split(":")[0])
            return {"accessToken": "test"}
        if method == "POST" and path.endswith(":getIamPolicy"):
            return {
                "etag": self.project_etag,
                "bindings": [
                    {
                        "role": "projects/cache-project/roles/worker",
                        "members": ["serviceAccount:" + POLICY.worker],
                    }
                ],
            }
        if method != "GET":
            raise AssertionError("Unexpected mutation")
        if path.endswith("/projects/" + PROJECT):
            return {"projectNumber": "1234"}
        if path.endswith("/roles/worker"):
            return {"includedPermissions": self.permissions}
        if path == URL:
            return self.info
        if path == URL + "/iam?optionsRequestedPolicyVersion=3":
            return self.bucket
        if path.startswith(URL + "/managedFolders?") or path.endswith(
            "/managedFolders"
        ):
            items = self.folders[1:] if "?" in path else self.folders[:1]
            return {
                "items": [
                    {
                        "name": f,
                        "bucket": NAME,
                        "metageneration": "1",
                        "createTime": "created",
                    }
                    for f in items
                ],
                "nextPageToken": "" if "?" in path else "next",
            }
        if "/iam/testPermissions?" in path:
            return self.check(self, path)
        for area, grants in self.bindings.items():
            if (
                path
                == URL
                + f"/managedFolders/{area}%2F/iam?optionsRequestedPolicyVersion=3"
            ):
                return {"etag": self.version, "bindings": grants}
        raise AssertionError(path)


class ManagedAccess(unittest.TestCase):
    def setUp(self):
        self.cloud = Launcher()
        self.probe = self.enterContext(
            patch.object(Cloud, "call", autospec=True, side_effect=self.cloud.check)
        )

    def ensure(self, policy=POLICY):
        return cache_storage.ensure(self.cloud, policy, ZONE, SCOPE, create=True)

    def test_actual_principals_and_explicit_launcher(self):
        self.assertEqual(self.ensure(), NAME)
        self.assertCountEqual(
            self.cloud.tokens, [POLICY.worker, POLICY.builder, POLICY.publisher]
        )
        self.assertEqual(len(self.cloud.calls), 13)
        self.assertIn((POLICY.worker, "control"), self.cloud.calls)

    def test_gcs_empty_policy_envelope_must_identify_this_bucket(self):
        self.cloud.bucket = {
            "kind": "storage#policy",
            "resourceId": "projects/_/buckets/" + NAME,
            "etag": "CAI=",
        }
        self.assertEqual(self.ensure(), NAME)
        self.cloud.bucket["resourceId"] = "projects/_/buckets/other"
        with self.assertRaisesRegex(ValueError, "policy evidence"):
            self.ensure()

    def test_no_provisioning_and_no_implicit_trust(self):
        for policy in (
            replace(POLICY, allow_project_defaults=True),
            replace(POLICY, scope="b" * 64),
            replace(
                POLICY,
                inherited={
                    PARENT: "reviewed",
                    "//cloudresourcemanager.googleapis.com/organizations/1": "opaque",
                },
            ),
        ):
            with self.assertRaises(ValueError):
                self.ensure(policy)
        self.cloud.info = None
        with self.assertRaisesRegex(ValueError, "administrator"):
            self.ensure()
        self.assertEqual(self.cloud.tokens, [])

    def test_project_etag_and_role_contents_are_independent(self):
        self.cloud.project_etag = "changed"
        with self.assertRaisesRegex(ValueError, "project policy"):
            self.ensure()
        self.cloud.project_etag = "reviewed"
        for permission in [
            "storage.objects.update",
            "iam.serviceAccounts.getAccessToken",
            "resourcemanager.projects.setIamPolicy",
        ]:
            self.cloud.permissions = [permission]
            with self.assertRaisesRegex(ValueError, "broad"):
                self.ensure()
        self.assertEqual(self.cloud.tokens, [])

    def test_extra_members_and_unexpected_folders_block_probes(self):
        self.cloud.bucket["bindings"] = [
            {
                "role": "roles/storage.legacyBucketOwner",
                "members": ["projectOwner:" + PROJECT],
            }
        ]
        with self.assertRaises(ValueError):
            self.ensure()
        self.cloud.bucket["bindings"] = []
        self.cloud.folders.append("committed/hidden/")
        with self.assertRaisesRegex(ValueError, "managed folders"):
            self.ensure()
        self.cloud.folders.pop()
        self.cloud.bindings["candidate"].append(binding("Viewer", POLICY.worker))
        with self.assertRaisesRegex(ValueError, "folder access"):
            self.ensure()
        self.assertEqual(self.cloud.tokens, [])

    def test_grant_mismatch_and_hidden_decision(self):
        self.cloud.grants[(POLICY.worker, "committed")] = []
        with self.assertRaises(ValueError):
            self.ensure()
        self.cloud.grants[(POLICY.worker, "committed")] = ["storage.objects.get"]
        self.cloud.grants[(POLICY.builder, "control")] = ["storage.objects.create"]
        with self.assertRaises(ValueError):
            self.ensure()
        self.probe.side_effect = lambda *a, **k: {}
        with self.assertRaisesRegex(ValueError, "probe"):
            self.ensure()

    def test_deny_inherited_folder_and_bucket_administration(self):
        for area, permission in [
            (NAME, "storage.buckets.update"),
            ("candidate", "storage.managedFolders.setIamPolicy"),
        ]:
            self.cloud.grants[(POLICY.worker, area)] = [permission]
            with self.assertRaisesRegex(ValueError, "administer"):
                self.ensure()
            del self.cloud.grants[(POLICY.worker, area)]

    def test_metadata_and_policy_reads_overlap_in_both_snapshots(self):
        pair = Barrier(2, timeout=3)
        call = self.cloud.call

        def overlap(path, *args, **kwargs):
            if path in {URL, URL + "/iam?optionsRequestedPolicyVersion=3"}:
                pair.wait()
            return call(path, *args, **kwargs)

        with patch.object(self.cloud, "call", side_effect=overlap):
            self.assertEqual(self.ensure(), NAME)

    def test_probes_run_in_parallel_before_closing_snapshot(self):
        batch = Barrier(12, timeout=3)

        def overlap(*args, **kwargs):
            batch.wait()
            return self.cloud.check(*args, **kwargs)

        self.probe.side_effect = overlap
        self.assertEqual(self.ensure(), NAME)

    def test_bucket_changes_during_permission_probes_fail_closed(self):
        for field, key in (("bucket", "etag"), ("info", "metageneration")):

            def drift(*args, field=field, key=key, **kwargs):
                getattr(self.cloud, field)[key] = "changed"
                return self.cloud.check(*args, **kwargs)

            self.probe.side_effect = drift
            with (
                self.subTest(field=field),
                self.assertRaisesRegex(ValueError, "changed"),
            ):
                self.ensure()

    def test_prefetch_follows_all_probes_and_cannot_skip_drift_check(self):
        seen = []

        def prefetch(bucket):
            self.assertEqual(len(self.cloud.calls), 13)
            seen.append(bucket)
            self.cloud.version = "changed"

        with self.assertRaisesRegex(ValueError, "changed"):
            cache_storage.ensure(self.cloud, POLICY, ZONE, SCOPE, authorized=prefetch)
        self.assertEqual(seen, [NAME])

    def test_denied_or_missing_bucket_never_starts_prefetch(self):
        seen = []
        self.cloud.grants[(POLICY.worker, "committed")] = []
        with self.assertRaisesRegex(ValueError, "administrator"):
            cache_storage.ensure(
                self.cloud, POLICY, ZONE, SCOPE, authorized=seen.append
            )
        self.cloud.info = None
        self.assertIsNone(
            cache_storage.ensure(
                self.cloud, POLICY, ZONE, SCOPE, authorized=seen.append
            )
        )
        self.assertEqual(seen, [])

    def test_folder_policy_drift(self):
        def drift(*args, **kwargs):
            self.cloud.version = "changed"
            return self.cloud.check(*args, **kwargs)

        self.probe.side_effect = drift
        with self.assertRaisesRegex(ValueError, "changed"):
            self.ensure()

    def test_credential_renewal_and_wrong_project(self):
        with self.assertRaises(ValueError):
            cache_access.Principal(
                self.cloud, "worker@other-project.iam.gserviceaccount.com"
            )
        client = cache_access.Principal(self.cloud, POLICY.publisher)
        with self.assertRaisesRegex(ValueError, "restricted"):
            client.call("https://example.org/storage/v1/b/")
        client.renew = 0
        cache_access._permissions(client, URL + "/managedFolders/committed%2F", OBJECTS)
        self.assertEqual(self.cloud.tokens, [POLICY.publisher, POLICY.publisher])


class RuntimeProfile(unittest.TestCase):
    def test_owner_profile_precedes_delegation(self):
        import json
        import tempfile
        from dataclasses import asdict
        from pathlib import Path

        from vp import cache_launch

        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(patch.object(cache_launch, "ROOT", root))
        self.enterContext(patch("vp.runtime.audience", return_value=SCOPE))
        cloud = Launcher()
        path = root / (SCOPE + ".json")
        source = object()
        with self.assertRaisesRegex(ValueError, "Missing runtime profile"):
            cache_launch.configured(cloud, source)
        profile = {
            "policy": asdict(POLICY),
            "directory_zone": ZONE,
            "image": "example.org/repo/tool@sha256:" + "b" * 64,
        }
        path.write_text(json.dumps(profile))
        with patch.object(
            cache_access, "Principal", wraps=cache_access.Principal
        ) as delegate:
            path.chmod(0o666)
            with self.assertRaises(ValueError):
                cache_launch.configured(cloud, source)
            path.chmod(0o600)
            path.write_text(json.dumps({**profile, "directory_zone": "invalid"}))
            with self.assertRaises(ValueError):
                cache_launch.configured(cloud, source)
            delegate.assert_not_called()
            path.write_text(json.dumps(profile))
            cache = cache_launch.configured(cloud, source)
            self.assertEqual(cache.policy, POLICY)
            delegate.assert_called_once_with(cloud, POLICY.publisher)
