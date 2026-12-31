"""Replay regional bucket discovery, creation and rejection without cloud access."""

import unittest
from copy import deepcopy
from dataclasses import replace
from unittest.mock import patch

from vp import buckets, cache_storage, project
from vp.cloud import TROUBLESHOOT, ApiError

PROJECT = "cache-project"
PARENT = "//cloudresourcemanager.googleapis.com/projects/" + PROJECT
ZONE = "asia-east1-b"
SCOPE = "a" * 64
POLICY = cache_storage.Policy(
    PROJECT,
    SCOPE,
    "worker@cache-project.iam.gserviceaccount.com",
    "builder@cache-project.iam.gserviceaccount.com",
    "publisher@cache-project.iam.gserviceaccount.com",
    {PARENT: "reviewed"},
    allow_project_defaults=True,
)
NAME = POLICY.bucket(ZONE)
URL = project.STORAGE + "/" + NAME
CREATE = project.STORAGE + "?project=" + PROJECT


class Storage:
    project = PROJECT
    service_account = POLICY.worker
    account = "launcher@example.org"

    def __init__(self):
        self.calls = []
        self.info = None
        self.race = False
        self.bindings = [
            {
                "role": "roles/storage.legacyBucketOwner",
                "members": ["projectOwner:cache-project"],
            }
        ]
        self.versions = {PARENT: "reviewed"}
        self.grants = {
            ("worker", "committed", "get"),
            ("builder", "candidate", "create"),
            ("publisher", "candidate", "get"),
            ("publisher", "committed", "get"),
            ("publisher", "committed", "create"),
        }
        self.unknown = False

    def call(self, path, method="GET", body=None, *, missing=False):
        self.calls.append((method, path))
        if method == "GET":
            if (
                path
                == "https://cloudresourcemanager.googleapis.com/v1/projects/" + PROJECT
            ):
                return {"projectNumber": "1234"}
            if path == URL and (missing or self.info):
                return deepcopy(self.info)
            if path == URL + "/iam?optionsRequestedPolicyVersion=3":
                return {"bindings": self.bindings, "etag": "current"}
        if path == CREATE and method == "POST":
            self.info = dict(body, projectNumber="1234", metageneration="1")
            if self.race:
                self.info["location"] = "US"
                raise ApiError(409, "concurrent create")
            return self.info
        if path == TROUBLESHOOT and method == "POST":
            request = body["accessTuple"]
            versions = self.versions.copy()
            granted = request["permission"] == "storage.buckets.create"
            if not granted:
                versions["//storage.googleapis.com/projects/_/buckets/" + NAME] = None
                obj = request["conditionContext"]["resource"]
                role = request["principal"].split("@")[0]
                area = obj["name"].split("/")[-2]
                op = request["permission"].split(".")[-1]
                granted = (role, area, op) in self.grants
            state = "CAN_ACCESS" if granted else "CANNOT_ACCESS"
            return {
                "overallAccessState": "UNKNOWN_INFO" if self.unknown else state,
                "allowPolicyExplanation": {
                    "explainedPolicies": [
                        {
                            "fullResourceName": name,
                            "policy": {"etag": etag} if etag else {},
                        }
                        for name, etag in versions.items()
                    ]
                },
            }
        raise AssertionError((method, path))


class RegionalStorage(unittest.TestCase):
    def setUp(self):
        self.cloud = Storage()

    def ensure(self, *, policy=POLICY, zone=ZONE, create=True):
        return cache_storage.ensure(self.cloud, policy, zone, SCOPE, create=create)

    def test_plan_create_reuse_and_no_policy_writes(self):
        self.assertIsNone(self.ensure(create=False))
        self.assertTrue(all(method == "GET" for method, _ in self.cloud.calls))
        self.assertEqual(self.ensure(), NAME)
        self.assertEqual(self.cloud.info["location"], "asia-east1")
        self.assertEqual(self.cloud.info["storageClass"], "STANDARD")
        self.assertEqual(self.ensure(zone="asia-east1-c"), NAME)
        self.assertEqual(self.cloud.calls.count(("POST", CREATE)), 1)
        self.assertNotEqual(POLICY.bucket("asia-east2-a"), NAME)
        self.assertNotEqual(replace(POLICY, scope="b" * 64).bucket(ZONE), NAME)

    def test_unmanaged_bucket_never_starts_prefetch(self):
        seen = []
        self.assertEqual(
            cache_storage.ensure(
                self.cloud, POLICY, ZONE, SCOPE, create=True, authorized=seen.append
            ),
            NAME,
        )
        self.assertEqual(seen, [])

    def test_reviewed_inheritance_can_supply_all_grants(self):
        self.ensure()
        self.cloud.bindings.clear()
        policy = replace(POLICY, allow_project_defaults=False)
        self.assertEqual(self.ensure(policy=policy, create=False), NAME)
        self.cloud.grants.clear()
        with self.assertRaisesRegex(ValueError, "administrator"):
            self.ensure(policy=policy, create=False)

    def test_prepared_bucket_requires_explicit_prefix(self):
        self.ensure()
        policy = replace(POLICY, allow_project_defaults=False)
        binding = {
            "role": "roles/storage.objectViewer",
            "members": ["serviceAccount:" + POLICY.worker],
            "condition": {
                "expression": f'resource.name.startsWith("projects/_/buckets/{NAME}/objects/committed/")'
            },
        }
        self.cloud.bindings = [binding]
        self.assertEqual(self.ensure(policy=policy), NAME)
        del binding["condition"]
        with self.assertRaisesRegex(ValueError, "administrator"):
            self.ensure(policy=policy)

    def test_wrong_scope_identity_or_zone_stops_before_lookup(self):
        for policy in (
            replace(POLICY, project="wrong"),
            replace(POLICY, scope="c" * 64),
            replace(POLICY, builder=POLICY.publisher),
            replace(POLICY, worker=POLICY.builder),
            replace(POLICY, inherited={}),
        ):
            with self.assertRaises(ValueError):
                self.ensure(policy=policy)
        with self.assertRaises(ValueError):
            self.ensure(zone="asia-east1")
        self.assertFalse(self.cloud.calls)

    def test_unapproved_defaults_and_stale_inheritance_stop_creation(self):
        with self.assertRaisesRegex(ValueError, "administrator"):
            self.ensure(policy=replace(POLICY, allow_project_defaults=False))
        self.cloud.versions[PARENT] = "changed"
        with self.assertRaisesRegex(ValueError, "policies"):
            self.ensure()
        self.assertNotIn(("POST", CREATE), self.cloud.calls)

    def test_conflict_is_revalidated(self):
        self.cloud.race = True
        with self.assertRaisesRegex(ValueError, "mismatched"):
            self.ensure()
        self.assertEqual(self.cloud.calls.count(("POST", CREATE)), 1)

    def test_wrong_owner_location_policy_or_lifecycle(self):
        self.ensure()
        actual = self.cloud.info
        for changes in (
            {"projectNumber": "foreign"},
            {"location": "asia-east2"},
            {"labels": {}},
            {"name": "other"},
            {"storageClass": "NEARLINE"},
            {"lifecycle": {"rule": [{"action": {"type": "Delete"}}]}},
            {"iamConfiguration": {"publicAccessPrevention": "enforced"}},
            {"iamConfiguration": {"uniformBucketLevelAccess": {"enabled": True}}},
        ):
            self.cloud.info = dict(actual, **changes)
            with self.subTest(changes=changes), self.assertRaises(ValueError):
                self.ensure()

    def test_foreign_reader_and_unknown_effective_access(self):
        self.ensure()
        self.cloud.bindings[0]["members"].append("user:other@example.org")
        with self.assertRaisesRegex(ValueError, "administrator"):
            self.ensure()
        self.cloud.bindings[0]["members"].pop()
        self.cloud.unknown = True
        with self.assertRaisesRegex(ValueError, "Cannot verify"):
            self.ensure()

    def test_missing_read_and_inherited_excess_permissions(self):
        self.ensure()
        for change in (
            ("worker", "committed", "get"),
            ("worker", "candidate", "get"),
            ("worker", "committed", "delete"),
            ("builder", "committed", "create"),
            ("publisher", "candidate", "update"),
        ):
            self.cloud.grants.symmetric_difference_update({change})
            with (
                self.subTest(change=change),
                self.assertRaisesRegex(ValueError, "administrator"),
            ):
                self.ensure()
            self.cloud.grants.symmetric_difference_update({change})

    def test_hidden_ancestor_and_changed_bucket_are_rejected(self):
        self.ensure()
        self.cloud.versions[""] = None
        with self.assertRaisesRegex(ValueError, "policies"):
            self.ensure()
        del self.cloud.versions[""]
        call = self.cloud.call
        for changed in ("policy", "metadata"):

            def drift(path, *args, changed=changed, **kwargs):
                data = call(path, *args, **kwargs)
                if path == URL and not kwargs.get("missing") and changed == "metadata":
                    data["metageneration"] = "2"
                if path.startswith(URL + "/iam") and changed == "policy":
                    data["etag"] = str(len(self.cloud.calls))
                return data

            with (
                patch.object(self.cloud, "call", side_effect=drift),
                self.assertRaisesRegex(ValueError, "changed"),
            ):
                self.ensure()

    def test_access_denial_is_not_a_miss(self):
        call = self.cloud.call

        def denied(path, *args, **kwargs):
            if path == URL:
                raise ApiError(403, "denied")
            return call(path, *args, **kwargs)

        with (
            patch.object(self.cloud, "call", side_effect=denied),
            self.assertRaisesRegex(RuntimeError, "administrator"),
        ):
            self.ensure()
        self.assertNotIn(("POST", CREATE), self.cloud.calls)

    def test_cache_cannot_be_repurposed_for_writable_saves(self):
        for action in (buckets.ensure, buckets.select, project.bucket):
            with self.assertRaises(ValueError):
                action(self.cloud, NAME)
        self.assertFalse(self.cloud.calls)
