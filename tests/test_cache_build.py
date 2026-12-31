"""Offline coverage for regional Cloud Build submission and crash recovery."""

import unittest
from copy import deepcopy
from types import SimpleNamespace
from unittest.mock import Mock, patch
from urllib.parse import parse_qs, urlsplit

from vp.cache_build import Builds
from vp.cache_recipe import recipe
from vp.cloud import ApiError, Cloud
from vp.environment import CACHE_PREFIX

PROJECT = "cache-project"
BUILDER = f"builder@{PROJECT}.iam.gserviceaccount.com"
REGION = "asia-east1"
TOKEN = "a" * 32
TAG = "vp-cache-" + TOKEN
ID = "12345678-abcd-1234-abcd-0123456789ab"
RESOURCE = f"projects/{PROJECT}/locations/{REGION}/builds"
URL = "https://cloudbuild.googleapis.com/v1/" + RESOURCE


class BuildTests(unittest.TestCase):
    def setUp(self):
        self.cloud = Mock(
            project=PROJECT,
            account="launcher@example.org",
            service_account=f"worker@{PROJECT}.iam.gserviceaccount.com",
        )
        self.client = Builds(self.cloud, REGION, builder=BUILDER)
        source = SimpleNamespace(
            origin="https://github.com/example/repo",
            revision="b" * 40,
            manifests={"pyproject.toml": b""},
        )
        self.body = recipe(
            source,
            "source",
            CACHE_PREFIX + "d" * 40,
            f"candidate/{TOKEN}.tar.zst",
            service_account=f"projects/{PROJECT}/serviceAccounts/{BUILDER}",
            image="gcr.io/cache-project/tools@sha256:" + "c" * 64,
            github_secret=f"projects/{PROJECT}/secrets/repo/versions/1",
        )

    def build(self, ident=ID):
        return dict(
            deepcopy(self.body),
            projectId=PROJECT,
            tags=[TAG],
            id=ident,
            name=f"{RESOURCE}/{ident}",
            status="WORKING",
        )

    def test_create_and_poll(self):
        build = self.build()
        build["steps"][0].update(status="SUCCESS", timing={}, pullTiming={}, exitCode=0)
        self.cloud.call.side_effect = [{"metadata": {"build": build}}, build]
        self.assertEqual(self.client.submit(TOKEN, self.body), ID)
        self.cloud.call.assert_called_once_with(
            URL, "POST", dict(self.body, tags=[TAG])
        )
        self.assertNotIn("tags", self.body)
        self.assertIs(self.client.get(ID, TOKEN, expected=self.body), build)
        self.cloud.call.assert_called_with(URL + "/" + ID)

    def test_default_pool_only(self):
        build = self.build()
        self.cloud.call.return_value = build
        build["options"]["pool"] = {}
        self.assertIs(self.client.get(ID, TOKEN, expected=self.body), build)
        build["options"]["pool"]["name"] = "unapproved"
        with self.assertRaises(ValueError):
            self.client.get(ID, TOKEN, expected=self.body)

    def test_no_post_retry_after_ambiguous_timeout(self):
        cloud = Cloud.__new__(Cloud)
        cloud.project, cloud.account, cloud.service_account = (
            PROJECT,
            self.cloud.account,
            self.cloud.service_account,
        )
        cloud.token, cloud.context = "test", None
        cloud.connections = SimpleNamespace(hosts=())
        client = Builds(cloud, REGION, builder=BUILDER)
        with patch("vp.cloud.urllib.request.urlopen", side_effect=TimeoutError) as send:
            with self.assertRaises(TimeoutError):
                client.submit(TOKEN, self.body)
            send.assert_called_once()

    def test_recovery_reads_all_pages(self):
        self.cloud.call.side_effect = [
            {"nextPageToken": "a+/="},
            {"builds": [self.build()], "nextPageToken": "last"},
            {},
        ]
        self.assertEqual(self.client.find(TOKEN), ID)
        calls = self.cloud.call.call_args_list
        self.assertEqual(len(calls), 3)
        self.assertEqual(
            parse_qs(urlsplit(calls[1].args[0]).query),
            {"filter": [f'tags="{TAG}"'], "pageToken": ["a+/="]},
        )

    def test_recovery_fails_closed(self):
        first = {"builds": [self.build()], "nextPageToken": "again"}
        for last in [
            first,
            {"builds": [self.build("0" + ID[1:])]},
            {"builds": {}},
            {"error": {"code": 400}},
        ]:
            with self.subTest(last=last):
                self.cloud.call.side_effect = [first, last]
                with self.assertRaises(ValueError):
                    self.client.find(TOKEN)
        self.cloud.call.side_effect = [ApiError(403, "denied"), {}]
        with self.assertRaises(ApiError):
            self.client.find(TOKEN)
        self.assertIsNone(self.client.find(TOKEN))

    def test_no_requests_for_bad_input(self):
        for builder in [
            self.cloud.service_account,
            BUILDER.replace(PROJECT, "different"),
            "",
        ]:
            with self.assertRaises(ValueError):
                Builds(self.cloud, REGION, builder=builder)
        for fields in [
            {"tags": ["mine"]},
            {"serviceAccount": "default"},
            {"secrets": ["inline"]},
            {"options": {}},
        ]:
            with self.assertRaises(ValueError):
                self.client.submit(TOKEN, dict(self.body, **fields))
        with self.assertRaises(ValueError):
            self.client.get("../builds", TOKEN, expected=self.body)
        with self.assertRaises(ValueError):
            self.client.find('" OR true')
        self.cloud.call.assert_not_called()

    def test_reject_unrelated_create_and_recovery(self):
        for fields in [
            {"projectId": "other"},
            {"name": f"{RESOURCE}/{ID}".replace(REGION, "us-west1")},
            {"tags": [TAG, "extra"]},
            {"serviceAccount": "default"},
            {"id": "bad"},
        ]:
            build = dict(self.build(), **fields)
            self.cloud.call.side_effect = [
                {"metadata": {"build": build}},
                {"builds": [build]},
            ]
            with self.assertRaises(ValueError):
                self.client.submit(TOKEN, self.body)
            with self.assertRaises(ValueError):
                self.client.find(TOKEN)

    def test_numeric_project_name_requires_confirmation(self):
        build = self.build()
        build["name"] = build["name"].replace(PROJECT, "123456789")
        self.cloud.call.return_value = build
        with patch(
            "vp.cache_build.project.project_number", return_value="123456789"
        ) as number:
            self.client.get(ID, TOKEN, expected=self.body)
            self.client.get(ID, TOKEN, expected=self.body)
            build["name"] = build["name"].replace("123456789", "999999")
            with self.assertRaises(ValueError):
                self.client.get(ID, TOKEN, expected=self.body)
            number.assert_called_once_with(self.cloud)

    def test_matching_tag_cannot_substitute_recipe(self):
        altered = self.build()
        altered["steps"][2]["allowFailure"] = True
        for build in [
            altered,
            self.build("0" + ID[1:]),
            dict(self.build(), availableSecrets={}),
            dict(self.build(), substitutions={"_ARG": "x"}),
            dict(self.build(), options={"env": ["KEY=value"]}),
        ]:
            self.cloud.call.return_value = build
            with self.assertRaises(ValueError):
                self.client.get(ID, TOKEN, expected=self.body)
