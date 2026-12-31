"""Exercise system image selection and management of retained CPU images."""

import argparse
import io
import unittest
from contextlib import redirect_stderr
from unittest.mock import Mock, patch

from vp import images, project, worker


def managed(identifier):
    return {
        "id": identifier,
        "name": "vp-demo-cpu-" + identifier * 16,
        "family": "vp-demo-cpu",
        "creationTimestamp": "2026-10-01",
        "status": "READY",
        "labels": {"managed-by": "vp", "verified": "yes"},
    }


class Images(unittest.TestCase):
    @staticmethod
    def parse(*args):
        parser = argparse.ArgumentParser()
        images.parser(parser)
        return parser.parse_args(args)

    def test_retired_build_and_verification_commands(self):
        for action in ("build", "verify"):
            with redirect_stderr(io.StringIO()), self.assertRaises(SystemExit):
                self.parse(action, "demo")

    def test_no_project_image_can_supply_a_runtime(self):
        cpu = "ubuntu-2404-noble-amd64-v20261201"
        gpu = worker.IMAGES["gpu"].split("/")[-1] + "-v20261215"
        for kind, name in (("cpu", cpu), ("gpu", gpu)):
            image = {
                "name": name,
                "id": "42",
                "status": "READY",
                "architecture": "X86_64",
            }
            image["family"] = worker.IMAGES[kind].split("/")[-1]
            if kind == "gpu":
                image.pop("architecture")
            cloud = Mock(call=Mock(return_value=image))
            selected, info = worker.select_image(cloud, kind, "auto", Mock())
            self.assertTrue(selected.endswith("/" + name))
            self.assertEqual((info["image_id"], info["match"]), ("42", "system"))
            cloud.call.assert_called_once_with(
                "https://compute.googleapis.com/compute/v1/" + worker.IMAGES[kind],
                missing=True,
            )
            for change in (
                {"deprecated": {"state": "DEPRECATED"}},
                {"id": ""},
                {"name": "attacker"},
                {"architecture": "ARM64"},
                {"status": "PENDING"},
            ):
                cloud.call.return_value = {**image, **change}
                with self.assertRaises(ValueError):
                    worker.select_image(cloud, kind, "auto", Mock())
            cloud.reset_mock()
            for choice in (
                "demo",
                managed("a")["name"],
                "projects/other/global/images/" + name,
            ):
                with self.assertRaises(ValueError):
                    worker.select_image(cloud, kind, choice, Mock())
            cloud.call.assert_not_called()

    def test_pagination_prune_and_replacement(self):
        old, new = managed("a"), managed("b")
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
        image = managed("a")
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
