"""Exercise discovery, immutable downloads and both consumers against real Git data."""

import io
import json
import subprocess
from contextlib import redirect_stdout
from dataclasses import replace
from types import SimpleNamespace
from unittest.mock import Mock, patch
from urllib.parse import parse_qs, urlsplit

from tests.test_worker import WorkerCase, git
from vp import ownership, project, recovery, restore, worker
from vp.cloud import Cloud


class Discovery(WorkerCase):
    def setUp(self):
        super().setUp()
        self.cloud = SimpleNamespace(
            project="project",
            workflow_region="us-east4",
            account="user@example.org",
            service_account="worker@example.org",
        )
        self.source = worker.prepare(self.repo, None, self.root)
        self.owner = ownership.owner_id(self.cloud)
        self.scope = restore.repository_id("", "demo", "main")
        self.archive_dir = self.root / "save"
        self.archive_dir.mkdir()
        self.pages = [[]]
        self.cloud.call = Mock(side_effect=self.read_cloud)

    def read_cloud(self, url):
        if "cloudresourcemanager" in url:
            return {"projectNumber": "13"}
        if url.endswith("/original-bucket"):
            return {
                "name": "original-bucket",
                "projectNumber": "13",
                "iamConfiguration": {
                    "uniformBucketLevelAccess": {"enabled": True},
                    "publicAccessPrevention": "enforced",
                },
            }
        query = parse_qs(urlsplit(url).query)
        index = int(query.get("pageToken", [0])[0])
        result = {"items": self.pages[index]}
        if index + 1 < len(self.pages):
            result["nextPageToken"] = str(index + 1)
        return result

    def item(self, stamp, *, base=None, owner=None, repo=None):
        with patch.object(
            restore.time, "time_ns", return_value=1700000000000000000 + stamp
        ):
            key = restore.object_key(
                owner or self.owner,
                repo or self.scope,
                base or self.revision,
                "vp-cpu-1-1",
                self.archive,
            )
        return {
            "name": key,
            "size": str(self.archive.stat().st_size),
            "generation": "123",
        }

    def save(self):
        self.archive, _ = recovery.snapshot(self.repo, self.revision, self.archive_dir)
        self.pages = [[self.item(1)]]

    def download(self, cmd, **kwargs):
        if cmd[0] != "gcloud":
            return self.real_run(cmd, **kwargs)
        self.assertTrue(cmd[-2].endswith("#123"))
        self.assertIn("--account=user@example.org", cmd)
        self.assertIn("--project=project", cmd)
        cmd[-1].write_bytes(self.archive.read_bytes())
        return SimpleNamespace(returncode=0)

    def downloads(self):
        self.real_run = subprocess.run
        return patch.object(restore.subprocess, "run", side_effect=self.download)

    def test_all_shows_bucket_and_only_this_owner_across_branches(self):
        self.save()
        self.pages.append([self.item(2, repo="c" * 32), self.item(3, owner="b" * 32)])
        with (
            patch.object(restore.buckets, "default", return_value="original-bucket"),
            redirect_stdout(io.StringIO()) as out,
        ):
            restore.run(self.cloud, None, SimpleNamespace(all=True, json=False))
        self.assertIn("gs://original-bucket/vp/recovery/", out.getvalue())
        for item in (self.pages[0][0], self.pages[1][0]):
            self.assertIn(restore.recovery_id(item["name"]), out.getvalue())
        self.assertNotIn(restore.recovery_id(self.pages[1][1]["name"]), out.getvalue())

    def test_all_uses_same_checkout_bucket_as_launch(self):
        with (
            patch.object(restore, "_rows", return_value=[]) as rows,
            redirect_stdout(io.StringIO()),
        ):
            restore.run(self.cloud, self.repo, SimpleNamespace(all=True, json=False))
        rows.assert_called_once_with(self.cloud, "original-bucket", None, True)

    def test_project_quota(self):
        """Scope project metadata and permission reads to the selected project."""
        with patch.object(Cloud, "refresh"):
            client = Cloud(self.cloud)
        client.token = "test"
        with patch("urllib.request.urlopen") as send, patch.object(client.connections, "open", send):
            send.return_value.__enter__.return_value.read.return_value = (
                b'{"projectNumber":"13"}'
            )
            self.assertEqual(project.project_number(client), "13")
            request = send.call_args.args[0]
            self.assertEqual(request.get_header("X-goog-user-project"), client.project)
            probe = request.full_url + ":testIamPermissions"
            client.call(probe, "POST", {"permissions": ["compute.instances.get"]})
            self.assertEqual(
                send.call_args.args[0].get_header("X-goog-user-project"), client.project
            )
            policy = request.full_url + ":getIamPolicy"
            client.call(policy, "POST", {"options": {"requestedPolicyVersion": 3}})
            self.assertEqual(
                send.call_args.args[0].get_header("X-goog-user-project"), client.project
            )
            for url in (
                request.full_url + ":setIamPolicy",
                probe + "-other",
                policy + "-other",
            ):
                client.call(url, "POST", {})
                self.assertIsNone(
                    send.call_args.args[0].get_header("X-goog-user-project")
                )
            for url in (
                request.full_url + "-other",
                request.full_url + "/other",
                "/zones",
            ):
                client.call(url)
                self.assertIsNone(
                    send.call_args.args[0].get_header("X-goog-user-project")
                )
            client.account = client.service_account
            for url, method in (
                (request.full_url, "GET"),
                (probe, "POST"),
                (policy, "POST"),
            ):
                client.call(url, method)
                self.assertIsNone(
                    send.call_args.args[0].get_header("X-goog-user-project")
                )

    def test_reject_foreign_bucket(self):
        """A valid account still needs a private bucket belonging to this project."""
        foreign = self.read_cloud("https://example.invalid/original-bucket")
        foreign["projectNumber"] = "14"
        self.cloud.call.side_effect = [
            foreign,
            {"projectNumber": "13"},
            {"projectNumber": "13"},
            foreign,
        ]
        with self.assertRaisesRegex(ValueError, "foreign bucket"):
            restore.discover(self.cloud, self.source)
        self.assertEqual(self.cloud.call.call_count, 4)

    def test_latest_compatible(self):
        self.save()
        old, new = self.item(1), self.item(2)
        self.pages = [
            [old, self.item(9, owner="d" * 32)],
            [
                self.item(6, repo="e" * 32),
                self.item(7, base="1" * 40),
                new,
            ],
        ]
        row = restore._select(self.cloud, self.source, "latest")
        self.assertEqual(row["id"], restore.recovery_id(new["name"]))
        older = restore._select(
            self.cloud, self.source, restore.recovery_id(old["name"])
        )
        self.assertEqual(older["uri"], "gs://original-bucket/" + old["name"])
        self.assertEqual(
            [
                r["compatible"]
                for r in restore.discover(self.cloud, self.source, all_revisions=True)
            ],
            [False, True, True],
        )
        self.assertIn("pageToken=1", self.cloud.call.call_args.args[0])

    def test_reject_tampering(self):
        self.save()
        data = self.archive.read_bytes()
        self.archive.write_bytes(b"x" + data[1:])
        source, _ = restore.prepare(self.cloud, self.source, "latest")
        with (
            patch.object(
                restore.cache_transport,
                "download",
                return_value=self.archive.open("rb"),
            ),
            self.assertRaisesRegex(ValueError, "integrity"),
        ):
            restore.on_worker(source.recovery, self.revision)
        self.assertEqual(git(self.repo, "status", "--porcelain"), "")

    def test_no_unrelated_or_ambiguous_save(self):
        self.save()
        self.pages = [[self.item(1, base="2" * 40)]]
        with self.assertRaisesRegex(ValueError, "No matching save"):
            restore._select(self.cloud, self.source, "latest")
        self.pages = [[self.item(1), self.item(1)]]
        with self.assertRaisesRegex(ValueError, "Ambiguous"):
            restore._select(self.cloud, self.source, "latest")
        with self.assertRaisesRegex(ValueError, "foreign bucket"):
            restore.discover(self.cloud, replace(self.source, bucket=None))

    def test_origin_and_branch(self):
        def key(url, branch="main"):
            return restore.repository_id(url, "demo", branch)

        remote = key("git@github.com:Org/Repo.git")
        self.assertEqual(remote, key("https://github.com/org/repo"))
        self.assertEqual(remote, key("ssh://git@github.com:22/Org/Repo.git"))
        self.assertNotEqual(remote, key("https://github.com/org/repo", "other"))
        self.assertNotEqual(remote, key("https://elsewhere.org/org/repo"))
        self.assertNotEqual(remote, key(""))

    def test_launch_pins_metadata_only(self):
        self.save()
        with patch.object(restore, "_download", side_effect=AssertionError):
            source, info = restore.prepare(self.cloud, self.source, "latest")
        self.assertEqual(source.manifests, self.source.manifests)
        self.assertEqual(source.recovery["object"], self.pages[0][0]["name"])
        self.assertEqual(source.recovery["generation"], "123")
        self.assertEqual(info["base"], self.revision)
        for key, invalid in (
            ("generation", "latest"),
            ("size", -1),
            ("sha256", "a" * 64),
        ):
            with self.subTest(key=key), self.assertRaises(ValueError):
                restore.on_worker({**source.recovery, key: invalid}, self.revision)

    def test_preview_list_and_local_apply(self):
        path = self.repo / "file"
        path.write_text("change on worker\n")
        self.save()
        git(self.repo, "restore", "file")
        args = SimpleNamespace(selector="latest", list=True, plan=False, json=True)

        def run():
            out = io.StringIO()
            with redirect_stdout(out):
                restore.run(self.cloud, self.repo, args)
            return json.loads(out.getvalue())

        args.selector = run()[0]["id"]
        args.list = False
        with self.downloads():
            args.plan = True
            self.assertEqual(run()["changes"], 1)
            self.assertEqual(path.read_text(), "committed\n")
            args.plan = False
            self.assertEqual(run()["id"], args.selector)
            self.assertEqual(path.read_text(), "change on worker\n")
            with self.assertRaisesRegex(ValueError, "stash"):
                run()
