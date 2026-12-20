"""Exercise CLI diagnostics and preview behavior with isolated home directories."""

import io
import json
import os
import runpy
import subprocess
import tempfile
import unittest
from contextlib import chdir, redirect_stderr, redirect_stdout
from pathlib import Path
from unittest.mock import patch

from vp import config, gcp_setup, iap, network, onboarding, viper_setup
from vp.cloud import ApiError

CLI = Path(__file__).resolve().parents[1] / "vp/cli.py"


class Onboarding(unittest.TestCase):
    """Catch differences between the parser, settings, provider checks and output."""

    def setUp(self):
        self.home = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(chdir(self.home))
        self.enterContext(patch.dict(os.environ, {"HOME": str(self.home)}))
        self.cli = runpy.run_path(str(CLI))
        self.read_context = config._context
        self.context = self.enterContext(
            patch.object(
                config,
                "_context",
                return_value={
                    "project": "sample-project",
                    "account": "engineer@example.org",
                },
            )
        )
        self.enterContext(patch.object(onboarding.Cloud, "refresh"))
        self.enterContext(
            patch.object(
                onboarding.Cloud,
                "call",
                side_effect=AssertionError("unexpected API call"),
            )
        )

    def cli_result(self, *args):
        parser, parsed = self.cli["parse_cli"]([*args, "--json"])
        with redirect_stdout(io.StringIO()) as output:
            code = self.cli["dispatch"](parser, parsed)
        data = json.loads(output.getvalue())
        self.assertEqual(data["ok"], code == 0)
        return data

    def test_git_independent_of_gcloud(self):
        (self.home / ".git").mkdir()
        with patch.object(onboarding.git_access, "inspect", return_value=[]) as probe:
            self.assertTrue(self.cli_result("doctor", "git", "--push")["ok"])
        self.assertTrue(probe.call_args.kwargs["push"])
        self.context.assert_not_called()

    def test_slow_discovery_never_claims_missing_identity_or_prompts(self):
        self.context.side_effect = self.read_context
        with (
            patch(
                "subprocess.check_output",
                side_effect=subprocess.TimeoutExpired("gcloud", 30),
            ),
            patch("builtins.input", side_effect=AssertionError("unexpected sign-in")),
            patch("sys.stdin.isatty", return_value=True),
            patch.object(gcp_setup, "initialize") as setup,
        ):
            for command in (("doctor", "gcp"), ("init", "--admin"), ("cpu", "--plan")):
                with self.subTest(command=command):
                    result = self.cli_result(*command)
                    self.assertFalse(result["ok"])
                    (finding,) = result["checks"]
                    self.assertIn("gcloud config list timed out", finding["detail"])
                    self.assertIn("retry", finding["fix"])
            parser, args = self.cli["parse_cli"](["init"])
            with redirect_stdout(io.StringIO()) as output:
                self.assertEqual(self.cli["dispatch"](parser, args), 1)
            self.assertIn("gcloud config list timed out", output.getvalue())
            self.assertNotIn("login", output.getvalue())
            setup.assert_not_called()
            self.assertFalse((self.home / ".config").exists())

    def test_missing_sdk_and_unset_account_have_distinct_fixes(self):
        self.context.return_value = {}
        with patch("shutil.which", return_value=None):
            (finding,) = self.cli_result("doctor", "gcp")["checks"]
            self.assertIn("Install gcloud", finding["detail"])
        with patch("shutil.which", return_value="/usr/bin/gcloud"):
            result = self.cli_result("doctor", "gcp")
            self.assertIn("gcloud auth login", [v["fix"] for v in result["checks"]])

    def test_auth_timeout_uses_retry_instead_of_login(self):
        with patch.object(
            onboarding.Cloud,
            "refresh",
            side_effect=subprocess.TimeoutExpired("gcloud", 30),
        ):
            for command in (("doctor", "gcp"), ("cpu", "--plan")):
                with self.subTest(command=command):
                    (finding,) = self.cli_result(*command)["checks"]
                    self.assertIn("timed out", finding["detail"])
                    self.assertIn("retry", finding["fix"])
            parser, args = self.cli["parse_cli"](["release", "cpu"])
            with redirect_stdout(io.StringIO()) as output:
                self.assertEqual(self.cli["dispatch"](parser, args), 1)
            self.assertIn("gcloud auth list", output.getvalue())
            self.assertNotIn("login", output.getvalue())

    def test_bad_option_combination(self):
        with self.assertRaises(SystemExit) as stop, redirect_stderr(io.StringIO()):
            self.cli_result("doctor", "gcp", "--push")
        self.assertEqual(stop.exception.code, 2)
        self.context.assert_not_called()

    def test_invalid_configuration_is_json(self):
        (self.home / ".git").mkdir()
        (self.home / "vp.toml").write_text("[cpu]\nspot=42\n")
        result = self.cli_result("doctor")
        self.assertFalse(result["ok"])
        self.assertIn("spot", result["checks"][0]["detail"])

    def test_existing_gateway_skips_workflow(self):
        (self.home / ".git").mkdir()
        (self.home / "vp.toml").write_text('[network]\nnat="existing"\n')
        with (
            patch.object(iap, "ready", return_value=True),
            patch.object(network, "egress", return_value={"nat": "campus"}) as route,
            patch.object(network, "ready") as workflow,
        ):
            result = self.cli_result("doctor", "network")
        self.assertTrue(result["ok"])
        self.assertEqual(route.call_args.args[-1], "existing")
        workflow.assert_not_called()

    def test_administrative_visibility(self):
        with (
            patch.object(iap, "ready", side_effect=PermissionError("IAM read denied")),
            patch.object(network, "ready", side_effect=ApiError(403, "denied")),
            patch.object(network, "egress", return_value={}),
        ):
            result = self.cli_result("doctor", "network")
        self.assertEqual(
            [r["status"] for r in result["checks"][1:3]], ["warning", "warning"]
        )

    def test_admin_and_storage_preview_never_apply(self):
        (self.home / ".git").mkdir()
        with (
            patch.object(onboarding.git_access, "inspect", return_value=[]),
            patch.object(gcp_setup, "initialize", return_value=[]) as setup,
            patch.object(iap, "ready", return_value=True),
            patch.object(network, "ready", return_value=True),
            patch.object(network, "egress", return_value={}),
            patch.object(network, "setup") as nat,
            patch.object(iap, "setup") as ssh,
            patch.object(viper_setup, "initialize", return_value=[]) as storage,
            patch.object(onboarding, "_image", return_value=[]),
        ):
            self.assertTrue(
                self.cli_result("init", "--viper", "--admin", "--plan")["ok"]
            )
            self.assertIs(setup.call_args.kwargs["apply"], False)
            self.assertIs(storage.call_args.kwargs["apply"], False)
            self.assertEqual(list(self.home.iterdir()), [self.home / ".git"])
            ssh.assert_not_called()
            nat.assert_not_called()

    def test_failed_cloud_check_blocks_dependent_writes(self):
        error = {
            "name": "billing",
            "status": "error",
            "detail": "Disabled",
            "fix": "Check billing.",
        }
        with (
            patch.object(gcp_setup, "initialize", return_value=[error]),
            patch.object(iap, "ready", return_value=True),
            patch.object(network, "ready", return_value=True),
            patch.object(network, "egress", return_value={}),
            patch.object(network, "setup") as nat,
            patch.object(iap, "setup") as ssh,
        ):
            self.assertFalse(
                self.cli_result(
                    "init",
                    "--admin",
                    "--batch",
                    "--gcp",
                    "other-project",
                )["ok"]
            )
            self.assertFalse((self.home / ".config").exists())
            ssh.assert_not_called()
            nat.assert_not_called()

    def test_named_image_does_not_require_checkout(self):
        name = "vp-model-cpu-1234567890abcdef"
        with (
            patch.object(self.cli["images"], "run") as run,
            patch.object(
                onboarding.worker,
                "checkout",
                side_effect=AssertionError("image name used as checkout"),
            ),
        ):
            parser, args = self.cli["parse_cli"](["image", "inspect", name])
            self.cli["dispatch"](parser, args)
            self.assertEqual(run.call_args.args[1].project, name)
