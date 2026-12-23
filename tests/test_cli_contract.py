"""Keep resource discovery separate from launches and mutations."""

import io
import unittest
from contextlib import redirect_stderr

from vp.cli import parse_cli


class CommandContract(unittest.TestCase):
    def test_retired_and_misplaced_operations(self):
        for command in (
            "gpus asia-east1",
            "gpu list",
            "cpu list",
            "gpu --json list asia-east1",
            "restore --list",
            "restore --all",
            "restore list --plan",
            "restore list ID",
            "save --watch",
            "save --status",
            "save cpu --hush",
            "save cpu watch",
            "save watch --plan",
            "tunnel --clear",
            "tunnel my-secret",
            "account personal",
            "--owner",
            "--worker",
            "image update .",
            "target",
            "nat",
            "image",
            "bucket",
            "account",
            "project",
            "gpu list asia-east1 --plan",
        ):
            with (
                self.subTest(command=command),
                redirect_stderr(io.StringIO()),
                self.assertRaises(SystemExit) as error,
            ):
                parse_cli(command.split())
            self.assertEqual(error.exception.code, 2)

    def test_catalog_never_enters_launch_dispatch(self):
        for kind in ("cpu", "gpu"):
            _, args = parse_cli(
                [kind, "list", "asia-east1", "--account", "work", "--json"]
            )
            self.assertEqual(
                (args.kind, args.resource, args.region), ("catalog", kind, "asia-east1")
            )
            self.assertEqual(args.profile_override, "work")
            self.assertTrue(args.json)
            _, launch = parse_cli([kind, "--project", "list", "--plan"])
            self.assertEqual((launch.kind, launch.project), (kind, "list"))
