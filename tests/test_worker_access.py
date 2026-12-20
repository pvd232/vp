"""Offline onboarding and policy changes for new and existing workers."""

import io
import json
import unittest
from contextlib import redirect_stderr, redirect_stdout
from types import SimpleNamespace
from unittest.mock import patch

from vp import cli, config, gcp_setup, network, onboarding


class AccessTests(unittest.TestCase):
    def setUp(self):
        self.settings = config.Settings(
            project="sample-project", account="me@example.org"
        )
        self.cloud = SimpleNamespace(
            project=self.settings.project,
            account=self.settings.account,
            service_account=self.settings.service_account,
            settings=self.settings,
        )
        self.member = "serviceAccount:" + self.cloud.service_account
        self.owner = {
            "role": "roles/owner",
            "members": [self.member, "user:me@example.org"],
        }
        self.policy = []
        self.writes = []
        self.enterContext(
            patch("subprocess.Popen", side_effect=AssertionError("external command"))
        )
        self.enterContext(
            patch.object(network, "bindings", side_effect=lambda _: self.policy)
        )
        self.enterContext(patch.object(network, "_gcloud", side_effect=self.write))
        self.enterContext(patch.object(onboarding, "Cloud", return_value=self.cloud))
        self.setup = self.enterContext(
            patch.object(gcp_setup, "initialize", return_value=[])
        )
        self.enterContext(patch.object(onboarding, "_network", return_value=[]))
        self.enterContext(patch("sys.stdin.isatty", return_value=True))
        self.answer = self.enterContext(
            patch("builtins.input", side_effect=AssertionError("unexpected prompt"))
        )

    def write(self, cloud, *args):
        self.assertIs(cloud, self.cloud)
        self.assertEqual(args[0], "projects")
        self.assertEqual(
            args[2:],
            (
                "sample-project",
                "--member=" + self.member,
                "--role=roles/owner",
                "--condition=None",
            ),
        )
        self.writes.append(args[1])
        if args[1] == "add-iam-policy-binding":
            self.policy.append(self.owner)
        else:
            self.assertEqual(args[1], "remove-iam-policy-binding")
            self.policy.remove(self.owner)

    def invoke(self, line, code=0):
        _, args = cli.parse_cli(line.split())
        with redirect_stdout(io.StringIO()) as output:
            result = onboarding.run(args, self.settings, None)
        self.assertEqual(result, code, output.getvalue())
        return output.getvalue()

    def test_owner_and_worker_repeat_without_touching_other_grants(self):
        other = [
            dict(self.owner, condition={"expression": "false"}),
            dict(self.owner, members=["user:other@example.org"]),
        ]
        self.policy.extend(other)
        for mode in ("owner", "owner", "worker", "worker"):
            self.assertIn(mode.title() + " ·", self.invoke("init --" + mode))
        self.assertEqual(self.policy, other)
        self.assertEqual(
            self.writes, ["add-iam-policy-binding", "remove-iam-policy-binding"]
        )

    def test_prompt_for_new_project_and_no_silent_downgrade(self):
        self.answer.side_effect = ["", "no", "y"]
        for _ in range(2):
            self.assertIn("Worker ·", self.invoke("init --admin"))
        self.assertFalse(self.writes)
        self.assertIn("spending money", self.invoke("init --admin"))
        self.assertIn("Owner ·", self.invoke("init --admin"))
        self.assertEqual(self.writes, ["add-iam-policy-binding"])

    def test_preview_status_and_unattended_defaults_never_write(self):
        self.assertIn("Would grant", self.invoke("init --owner --plan"))
        self.assertIn("Worker ·", self.invoke("doctor"))
        self.invoke("init --admin --batch")
        self.policy.append(self.owner)
        self.assertIn("Would remove", self.invoke("init --worker --plan"))
        report = json.loads(self.invoke("doctor gcp --json"))
        self.assertTrue(
            any(r["detail"].startswith("Owner ·") for r in report["checks"])
        )
        self.assertFalse(self.writes)

    def test_grant_requires_setup_but_revocation_survives_setup_failure(self):
        self.setup.return_value = [onboarding._finding("billing", "Disabled", "error")]
        self.invoke("init --owner", 1)
        self.assertFalse(self.writes)
        self.policy.append(self.owner)
        self.invoke("init --worker", 1)
        self.assertEqual(self.writes, ["remove-iam-policy-binding"])

    def test_reject_worker_self_grant_and_wrong_project(self):
        self.cloud.account = self.cloud.service_account
        self.invoke("init --owner", 1)
        self.cloud.account = self.settings.account
        self.cloud.service_account = "worker@other-project.iam.gserviceaccount.com"
        self.invoke("init --owner", 1)
        self.assertFalse(self.writes)

    def test_mutually_exclusive(self):
        with redirect_stderr(io.StringIO()), self.assertRaises(SystemExit):
            cli.parse_cli(["init", "--owner", "--worker"])

    def test_denied_or_unverified_grant_is_not_success(self):
        with patch.object(network, "_gcloud", return_value=""):
            self.assertIn("not confirmed", self.invoke("init --owner", 1))
        with patch.object(network, "bindings", side_effect=PermissionError("denied")):
            self.assertIn("Unknown", self.invoke("doctor"))
            self.invoke("init --owner", 1)
        self.assertFalse(self.writes)

    def test_checkout_cannot_choose_the_owner_recipient(self):
        parser, args = cli.parse_cli(["init", "--owner"])
        forged = config.Settings(
            project="sample-project",
            account="me@example.org",
            service_account="other@sample-project.iam.gserviceaccount.com",
        )
        with (
            patch.object(onboarding, "repository", return_value="repo"),
            patch.object(config, "resolve", side_effect=[forged, self.settings]),
            redirect_stdout(io.StringIO()),
        ):
            self.assertEqual(cli.dispatch(parser, args), 1)
        self.setup.assert_not_called()
        self.assertFalse(self.writes)
