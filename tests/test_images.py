"""Exercise cache reuse and lifecycle without cloud resources."""

import argparse
import io
import json
import subprocess
import tempfile
import unittest
from contextlib import redirect_stdout
from datetime import UTC, datetime, timedelta
from pathlib import Path
from unittest.mock import Mock, patch

from vp import cli, images, project, worker

BASE = {"id": "42"}
FILES = {
    "pyproject.toml": b'[project]\nname="demo"\n',
    "uv.lock": b'[[package]]\nname="pkg"\nversion="1"\n',
    ".python-version": b"3.14",
}
UPDATED = {**FILES, "uv.lock": FILES["uv.lock"].replace(b'"1"', b'"2"')}


def seed(files=FILES):
    name, base, inputs = project.image_spec(
        Mock(call=Mock(return_value=BASE)), "demo", files
    )
    return {
        "id": name,
        "name": name,
        "family": "vp-demo-cpu",
        "creationTimestamp": "2026-10-01",
        "selfLink": "images/" + name,
        "status": "READY",
        "labels": {
            "managed-by": "vp",
            "verified": "yes",
            "runtime": project.runtime_key(base, inputs),
        },
    }


def client(*items, base=BASE):
    return Mock(
        project="lab-project", call=Mock(side_effect=[base, {"items": list(items)}])
    )


class Images(unittest.TestCase):
    def test_prefer_exact_then_compatible_and_respect_pin(self):
        old, current = seed(), seed(UPDATED)
        old["creationTimestamp"] = "2026-11-01"
        source = worker.Source(
            "demo", "main", "new", "", Path("/tmp/demo.bundle"), UPDATED
        )
        for choice, items, winner, mode in (
            ("auto", [old, current], current, "exact"),
            ("auto", [old], old, "compatible"),
            (old["name"], [old, current], old, "compatible"),
        ):
            link, rev, details = worker.select_image(
                client(*items), "cpu", choice, source
            )
            self.assertEqual(
                (link, rev, details["match"]), (winner["selfLink"], "new", mode)
            )
        with self.assertRaises(ValueError):
            worker.select_image(client(old), "cpu", current["name"], source)

    def test_incompatible_or_untrusted_images_are_skipped(self):
        old = seed()
        for delta in (
            {"status": "PENDING"},
            {"architecture": "ARM64"},
            {"family": "other"},
            {"deprecated": {"state": "DEPRECATED"}},
            {"labels": {**old["labels"], "verified": "no"}},
            {"labels": {**old["labels"], "runtime": "oldrecipe"}},
        ):
            self.assertIsNone(
                project.selection(client({**old, **delta}), "demo", UPDATED, "new")[
                    "link"
                ]
            )
        self.assertIsNone(
            project.selection(client(old, base={"id": "43"}), "demo", UPDATED, "new")[
                "link"
            ]
        )
        self.assertIsNone(
            project.selection(
                client(old), "demo", {**UPDATED, ".python-version": b"3.13"}, "new"
            )["link"]
        )

    def test_ubuntu_rollover_reuses_only_recent_identical_verified_inputs(self):
        now = datetime(2026, 12, 17, tzinfo=UTC)
        old = seed()
        prior = {
            **BASE,
            "creationTimestamp": "2026-12-10",
            "deprecated": {"state": "DEPRECATED"},
        }

        def choose(days, *, files=FILES, choice="auto", change=None, ubuntu=prior):
            image = {
                **old,
                "creationTimestamp": (now - timedelta(days=days)).isoformat(),
                **(change or {}),
            }
            cloud = Mock()
            cloud.call.side_effect = [
                {"id": "43"},
                {"items": [image]},
                {"items": [ubuntu]},
            ]
            with patch.object(project, "datetime", wraps=datetime) as clock:
                clock.now.return_value = now
                return project.selection(cloud, "demo", files, "new", choice=choice)

        hit = choose(6.999)
        self.assertEqual(hit["match"], "compatible")
        self.assertEqual(hit["link"], old["selfLink"])
        self.assertNotEqual(hit["expected"], hit["image"])
        self.assertIn("Ubuntu base changed", hit["reason"])
        for result in (
            choose(7),
            choose(-1),
            choose(1, files=UPDATED),
            choose(1, files={**FILES, ".python-version": b"3.13"}),
            choose(1, choice=old["name"]),
            choose(1, change={"creationTimestamp": "bad"}),
            choose(1, change={"labels": {**old["labels"], "verified": "no"}}),
            choose(1, change={"labels": {**old["labels"], "runtime": "other"}}),
            choose(1, ubuntu={**prior, "deprecated": {"state": "OBSOLETE"}}),
        ):
            self.assertIsNone(result["link"])

    def test_legacy_proof_from_git_without_storage_config(self):
        old = seed()
        del old["labels"]["runtime"]
        with tempfile.TemporaryDirectory() as directory:
            repo = Path(directory).resolve()

            def git(*args):
                subprocess.run(
                    [
                        "git",
                        "-C",
                        repo,
                        "-c",
                        "user.name=fixture",
                        "-c",
                        "user.email=test@example.org",
                        "-c",
                        "commit.gpgsign=false",
                        *args,
                    ],
                    check=True,
                )

            git("init", "-q", "-b", "main")
            for files in (FILES, UPDATED):
                for k, v in files.items():
                    (repo / k).write_bytes(v)
                git("add", ".")
                git("commit", "-qm", "fixture")
            (repo / "uv.lock").write_bytes(b"unstaged")
            revision = subprocess.check_output(
                ["git", "-C", repo, "rev-parse", "HEAD"], text=True
            ).strip()
            args = self.parse("inspect", str(repo), "--branch", "main", "--json")
            cloud = client(old)
            with redirect_stdout(io.StringIO()) as stream:
                images.run(cloud, args)
            result = json.loads(stream.getvalue())
            self.assertEqual(result["revision"], revision)
            self.assertEqual(result["changes"], ["pkg  1 → 2"])
            self.assertEqual(result["match"], "compatible")
            self.assertTrue(all(len(c.args) == 1 for c in cloud.call.call_args_list))
            self.assertEqual((repo / "uv.lock").read_bytes(), b"unstaged")
            with patch.object(project, "build") as build:
                cloud.settings.regions = ["europe-west4"]
                args = self.parse("update", str(repo), "--branch", "main", "--plan")
                images.run(cloud, args)
                build.assert_called_once_with(
                    cloud,
                    "demo",
                    UPDATED,
                    revision,
                    "europe-west4",
                    preview=True,
                    with_tunnel=False,
                )
                args = self.parse("build", str(repo), "--region", "us-central1")
                images.run(cloud, args)
                build.assert_called_with(
                    cloud,
                    "demo",
                    UPDATED,
                    revision,
                    "us-central1",
                    preview=False,
                    with_tunnel=False,
                )
            result = project.selection(
                client(old, base={"id": "44"}), "demo", UPDATED, revision, repo
            )
            self.assertEqual(
                (result["match"], result["revision"]), ("fallback", revision)
            )
            self.assertIn("older", result["reason"])
            with patch.object(project, "history", side_effect=AssertionError):
                for img in [seed(), seed(UPDATED)]:
                    self.assertIsNotNone(
                        project.selection(client(img), "demo", UPDATED, revision, repo)[
                            "link"
                        ]
                    )
            missing = "0" * 40
            result = project.selection(client(old), "demo", UPDATED, missing, repo)
            self.assertEqual(
                (result["match"], result["revision"]), ("fallback", missing)
            )

    @staticmethod
    def parse(*args):
        parser = argparse.ArgumentParser()
        images.parser(parser, region_name=cli.region_name)
        return parser.parse_args(args)

    def test_non_python_project_can_be_inspected_but_cannot_build_a_seed(self):
        source = Mock(manifests={}, revision="a" * 40)
        source.name = "demo"
        cloud = Mock(project="demo-cloud")
        with patch.object(worker, "prepare", return_value=source):
            with redirect_stdout(io.StringIO()) as stream:
                images.run(cloud, self.parse("inspect", ".", "--json"))
            result = json.loads(stream.getvalue())
            self.assertEqual(result["match"], "fallback")
            self.assertEqual(result["revision"], source.revision)
            with self.assertRaisesRegex(ValueError, "pyproject.toml"):
                images.run(cloud, self.parse("build", "."))
        cloud.call.assert_not_called()

    def test_only_verified_images_with_the_expected_ownership_can_be_reused(self):
        image = seed()
        foreign = {**image, "labels": {**image["labels"], "managed-by": "other"}}
        result = project.selection(client(foreign), "demo", FILES, "abc")
        self.assertEqual(result["match"], "fallback")
        with self.assertRaises(ValueError):
            images.removals([foreign], image["name"])

    def test_verified_exact_metadata_repair_is_explicit_and_idempotent(self):
        img = seed()
        img["labelFingerprint"] = "unchanged"
        labels = img["labels"]
        runtime = labels.pop("runtime")
        labels["custom"] = "keep"
        revision = "a" * 40
        with (
            patch.object(project, "machine", side_effect=AssertionError),
            patch.object(project, "operation") as publish,
        ):
            cloud = Mock()
            cloud.call.side_effect = [BASE, img] * 3
            project.build(cloud, "demo", FILES, revision, "us-west4", preview=True)
            self.assertEqual(
                project.selection(client(img), "demo", FILES, revision)["match"],
                "exact",
            )
            publish.assert_not_called()
            project.build(cloud, "demo", FILES, revision, "us-west4")
            metadata = dict(labels, runtime=runtime, revision=revision)
            publish.assert_called_once_with(
                cloud,
                "/global/images/" + img["name"] + "/setLabels",
                {"labels": metadata, "labelFingerprint": "unchanged"},
            )
            img["labels"] = metadata
            project.build(cloud, "demo", FILES, "b" * 40, "us-west4")
            self.assertEqual(publish.call_count, 1)
            cloud.call.side_effect = [BASE, img]
            with self.assertRaisesRegex(RuntimeError, "Unexpected image"):
                project.build(cloud, "demo", UPDATED, revision, "us-west4")
            self.assertEqual(publish.call_count, 1)

    def test_build_plan_and_publish_labels_after_check(self):
        img = seed()
        c = client()
        c.call.side_effect = [BASE, None]
        with patch.object(project, "create") as create:
            project.build(c, "demo", FILES, "new", "us-west4", preview=True)
            create.assert_not_called()
        c.call.side_effect = [
            BASE,
            {
                **img,
                "labelFingerprint": "f",
                "labels": {"managed-by": "vp", "verified": "no"},
            },
        ]
        with (
            patch.object(project, "machine"),
            patch.object(project, "run_remote"),
            patch.object(project, "operation") as publish,
        ):
            project.build(c, "demo", FILES, "new", "us-west4")
            self.assertEqual(
                publish.call_args.args[2]["labels"],
                {**img["labels"], "revision": "new"},
            )

    def test_pagination_prune_and_replacement(self):
        old, new = seed(), seed(UPDATED)
        new["creationTimestamp"] = "2026-12-01"
        c = Mock()
        c.call.side_effect = [
            {"items": [old, {"labels": {}}], "nextPageToken": "x&y"},
            {"items": [new]},
        ]
        self.assertEqual(images.removals(project.inventory(c)), [old])
        self.assertIn("pageToken=x%26y", c.call.call_args.args[0])
        with self.assertRaises(ValueError):
            images.removals([new], "demo")
        args = argparse.Namespace(action="prune", plan=True)
        c = Mock()
        with patch.object(
            project,
            "inventory",
            side_effect=[[new, old], [new, old], [new, {**old, "id": "different"}]],
        ):
            images.run(c, args)
            args.plan = False
            with self.assertRaises(RuntimeError):
                images.run(c, args)
            c.call.assert_not_called()

    def test_delete_requires_exact_name_and_fresh_inventory(self):
        image = seed()
        cloud = Mock()
        cloud.wait.return_value = {}
        with patch.object(project, "inventory", return_value=[image]) as inventory:
            images.run(cloud, self.parse("delete", image["name"], "--plan"))
            cloud.call.assert_not_called()
            images.run(cloud, self.parse("delete", image["name"]))
            cloud.call.assert_called_once_with(
                "/global/images/" + image["name"], "DELETE"
            )
            self.assertEqual(inventory.call_count, 3)
