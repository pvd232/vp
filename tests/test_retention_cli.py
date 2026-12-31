"""Check cache command routing without using credentials or cloud resources."""

import io
import json
import unittest
from contextlib import redirect_stderr, redirect_stdout
from unittest.mock import patch

from vp import cli

SCOPE = "a" * 64
RUNTIME = "b" * 64


class RetentionCLI(unittest.TestCase):
    def test_operator_context_and_actions(self):
        for action, tail, options in (
            ("list", [], {}),
            (
                "promote",
                [RUNTIME, "--profile", "gpu"],
                {"runtime": RUNTIME, "profile": "gpu"},
            ),
            ("pin", [RUNTIME], {"runtime": RUNTIME}),
            ("unpin", [RUNTIME, "--recovery"], {"runtime": RUNTIME, "recovery": True}),
            ("collect", ["us-west4"], {"region": "us-west4"}),
            ("collect", ["us-west4", "--apply"], {"region": "us-west4", "apply": True}),
        ):
            with (
                self.subTest(action=action, tail=tail),
                patch.object(cli.onboarding, "repository") as checkout,
                patch.object(cli.config, "resolve") as resolve,
                patch.object(cli.accounts, "credentials") as credentials,
                patch.object(cli, "Cloud") as cloud,
                patch.object(cli.cache_launch, "profile") as profile,
                patch("vp.cache_retention.run", return_value={"action": action}) as run,
                redirect_stdout(io.StringIO()) as out,
            ):
                cli.dispatch(
                    *cli.parse_cli(["cache", action, SCOPE, *tail, "--account", "lab"])
                )
                checkout.assert_not_called()
                resolve.assert_called_once_with(
                    gcp_project=None,
                    repository=None,
                    discover=True,
                    account_label="lab",
                )
                credentials.assert_called_once_with(
                    resolve.return_value, temporary=True
                )
                cloud.assert_called_once_with(resolve.return_value)
                profile.assert_called_once_with(cloud.return_value, SCOPE)
                expected = {
                    "runtime": None,
                    "profile": None,
                    "recovery": False,
                    "region": None,
                    "apply": False,
                }
                run.assert_called_once_with(
                    profile.return_value, action, **(expected | options)
                )
                self.assertEqual(json.loads(out.getvalue()), {"action": action})

    def test_invalid_commands_fail_before_account_lookup(self):
        for args in (
            ["list", "../" + SCOPE],
            ["pin", SCOPE, RUNTIME[:-1]],
            ["promote", SCOPE, RUNTIME],
            ["unpin", SCOPE, RUNTIME, "--apply"],
            ["collect", SCOPE, "us-west4", "--app"],
            ["collect", SCOPE, "us-west4", "--recovery"],
            ["collect", SCOPE, "../us-west4", "--apply"],
        ):
            with (
                self.subTest(args=args),
                redirect_stderr(io.StringIO()),
                self.assertRaises(SystemExit) as stop,
            ):
                cli.parse_cli(["cache", *args])
            self.assertEqual(stop.exception.code, 2)
