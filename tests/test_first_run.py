"""Check first use through the CLI with isolated settings and offline providers."""

import io
import json
import os
import subprocess
import tempfile
import unittest
from contextlib import chdir, redirect_stdout
from pathlib import Path
from unittest.mock import patch

from dgcloud import cli, config, gcp_setup, onboarding, progress


class FirstRun(unittest.TestCase):
    def setUp(self):
        self.home = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.repo = self.home / "project"
        (self.repo / ".git").mkdir(parents=True)
        (self.repo / "src").mkdir()
        self.user = self.home / ".config/dgcloud/config.toml"
        self.enterContext(chdir(self.repo / "src"))
        self.enterContext(patch.dict(os.environ, {"HOME": str(self.home)}))
        self.enterContext(patch("sys.stdin.isatty", return_value=True))
        self.enterContext(patch("shutil.which", return_value="/usr/bin/gcloud"))
        self.enterContext(patch("builtins.input", side_effect=AssertionError("prompt")))
        self.enterContext(patch("subprocess.Popen", side_effect=AssertionError("I/O")))
        self.enterContext(patch.object(onboarding.Cloud, "refresh"))
        self.enterContext(
            patch.object(
                onboarding.Cloud, "call", side_effect=AssertionError("API write")
            )
        )
        self.context = self.enterContext(
            patch.object(
                config,
                "_context",
                return_value={
                    "project": "active-lab",
                    "account": "researcher@example.org",
                },
            )
        )
        self.enterContext(
            patch.object(gcp_setup, "worker_is_owner", return_value=False)
        )
        self.setup = self.enterContext(
            patch.object(
                gcp_setup,
                "initialize",
                return_value=[
                    onboarding._finding(name, "ENABLED") for name in gcp_setup.SERVICES
                ],
            )
        )
        self.network_probe = onboarding._network
        self.route = self.enterContext(
            patch.object(onboarding, "_network", return_value=[])
        )
        self.git = self.enterContext(
            patch.object(onboarding.git_access, "inspect", return_value=[])
        )
        self.enterContext(
            patch.object(onboarding.viper_setup, "inspect", return_value=[])
        )
        self.enterContext(patch.object(onboarding, "_image", return_value=[]))

    def invoke(self, *words, expected=0):
        parser, args = cli.parse_cli(list(words))
        with redirect_stdout(io.StringIO()) as out:
            code = cli.dispatch(parser, args)
        self.assertEqual(code, expected, out.getvalue())
        return out.getvalue()

    def test_inferred_setup(self):
        """A checkout and active gcloud profile suffice, with one read per command."""
        for words in (("init",), ("init", "--gcp", "active-lab"), ("doctor",)):
            with self.subTest(words=words):
                self.context.reset_mock()
                text = self.invoke(*words)
                self.assertIn("active-lab · researcher@example.org", text)
                self.assertIn("vp cpu --plan", text)
                self.assertIn(f"{len(gcp_setup.SERVICES)} enabled", text)
                self.assertNotIn(gcp_setup.SERVICES[0], text)
                self.context.assert_called_once_with()
                self.assertEqual(self.git.call_args.args[0], self.repo)
                self.assertFalse(self.setup.call_args.kwargs["apply"])
                self.assertFalse(self.route.call_args.args[1])
                self.assertFalse(self.user.exists())
                self.assertFalse((self.repo / "dgcloud.toml").exists())

    def test_prompts_have_the_terminal_and_release_it_on_return(self):
        reporter = progress.Reporter("Checking Google Cloud access")

        def answer(prompt):
            self.assertTrue(reporter.terminal.locked(), prompt)
            return "n" if prompt.startswith("Sign in") else "invalid-project"

        with (
            patch.object(progress, "_active", reporter),
            patch("builtins.input", side_effect=answer) as prompts,
            patch("subprocess.check_output", return_value="first-lab\nsecond-lab\n"),
        ):
            for context in ({}, {"account": "researcher@example.org"}):
                self.context.return_value = context
                self.invoke("init", expected=1)
                self.assertFalse(reporter.terminal.locked())
            self.assertEqual(prompts.call_count, 2)

    def test_reject_ambiguous_project(self):
        """Never silently select a project or relaunch authentication on a bad choice."""
        self.context.return_value = {"account": "researcher@example.org"}
        with (
            patch("subprocess.check_output", return_value="first-lab\nsecond-lab\n"),
            patch("builtins.input", return_value="other-lab"),
        ):
            text = self.invoke("init", expected=1)
        self.assertIn("vp init --gcp", text)
        self.assertNotIn("auth login", text)
        self.assertNotIn("vp cpu --plan", text)
        self.context.assert_called_once_with()
        self.setup.assert_not_called()
        self.assertFalse(self.user.exists())

    def test_sole_visible_project(self):
        self.context.return_value = {"account": "researcher@example.org"}
        with patch(
            "subprocess.check_output", return_value="sole-project\n"
        ) as projects:
            self.invoke("init")
            self.context.assert_called_once_with()
            self.assertEqual(self.user.read_text(), '[gcp]\nproject = "sole-project"\n')
            saved = self.user.stat().st_mtime_ns
            self.invoke("init")
            projects.assert_called_once()
            self.assertEqual(self.user.stat().st_mtime_ns, saved)

    def test_read_only_override(self):
        project = ("--gcp", "other-lab")
        text = self.invoke("doctor", *project)
        self.assertIn("vp cpu --plan --gcp other-lab", text)
        result = json.loads(self.invoke("init", "--plan", "--json", *project))
        self.assertTrue(result["ok"])
        self.assertTrue(
            set(gcp_setup.SERVICES) <= {row["name"] for row in result["checks"]}
        )
        self.assertFalse(self.user.exists())

    def test_failure_preserves_defaults(self):
        self.route.return_value = [
            onboarding._finding("IAP", "Missing", "error", "vp doctor network")
        ]
        text = self.invoke("init", "--gcp", "other-lab", expected=1)
        self.assertIn("vp doctor network", text)
        self.assertNotIn("vp cpu --plan", text)
        self.assertFalse(self.user.exists())

    def test_failed_override_keeps_admin_and_storage_remedies_scoped(self):
        """Fixing a failed setup must never target the active project by mistake."""
        self.route.side_effect = self.network_probe
        project = ("--gcp", "other-lab")
        with (
            patch.object(onboarding.iap, "ready", return_value=False),
            patch.object(onboarding.network, "ready", return_value=True),
            patch.object(onboarding.network, "egress", return_value={}),
            patch.object(onboarding.viper_setup, "_head_config", return_value=None),
            patch.object(onboarding.Cloud, "call", return_value=None) as lookup,
        ):
            text = self.invoke("init", *project, expected=1)
            self.assertIn("vp init --admin --gcp other-lab", text)
            self.assertNotIn("vp cpu --plan", text)
            result = json.loads(
                self.invoke("init", "--plan", "--viper", "--json", *project, expected=1)
            )
            rows = {row["name"]: row for row in result["checks"]}
            self.assertEqual(
                rows["IAP"]["fix"], "vp init --admin --gcp other-lab"
            )
            for name in ("VIPER config", "VIPER bucket"):
                self.assertIn(
                    "vp init --viper --gcp other-lab", rows[name]["fix"]
                )
            self.assertNotIn("Defaults", rows)
            lookup.assert_called_once()
            self.assertEqual(lookup.call_args.kwargs, {"missing": True})
            self.assertFalse(self.user.exists())
            self.assertFalse((self.repo / "viper.toml").exists())
            self.assertEqual(config.resolve(repository=self.repo).project, "active-lab")
            default = self.invoke("init", expected=1)
            self.assertIn("vp init --admin\n", default)
            self.assertNotIn("--gcp", default)

    def test_diagnostic_retries_keep_selected_project(self):
        """Commands without project flags cannot safely retry an override."""
        self.route.side_effect = self.network_probe
        with (
            patch.object(onboarding.iap, "ready", return_value=True),
            patch.object(onboarding.network, "ready", return_value=True),
            patch.object(
                onboarding.network, "egress", side_effect=RuntimeError("route")
            ),
            patch.object(onboarding, "_image", side_effect=RuntimeError("image")),
        ):
            for args, expected in [
                (
                    [],
                    {
                        "route": "vp nat inspect us-east4",
                        "image": "vp image list",
                    },
                ),
                (
                    ["--gcp", "other-lab"],
                    {
                        "route": "vp doctor network --gcp other-lab",
                        "image": "vp doctor image --gcp other-lab",
                    },
                ),
            ]:
                report = json.loads(self.invoke("doctor", "--json", *args, expected=1))
                failures = {
                    row["detail"]: row["fix"]
                    for row in report["checks"]
                    if row["status"] == "error"
                }
                self.assertEqual(failures, expected)
                for command in failures.values():
                    _, parsed = cli.parse_cli(command.split()[1:])
                    if args:
                        self.assertEqual(parsed.gcp_project, "other-lab")
            self.assertFalse(self.user.exists())

    def test_restricted_project_listing(self):
        self.context.return_value = {"account": "researcher@example.org"}
        with patch(
            "subprocess.check_output",
            side_effect=subprocess.CalledProcessError(1, "gcloud"),
        ):
            text = self.invoke("init", expected=1)
        self.assertIn("vp init --gcp", text)
        self.assertNotIn("auth login", text)
        self.setup.assert_not_called()

    def test_keep_existing_settings(self):
        path = self.repo / "dgcloud.toml"
        path.write_text('[cpu]\nduration = "2h"\n')
        before = path.stat().st_mtime_ns
        text = self.invoke("init", "--gcp", "other-lab")
        self.assertIn("this invocation only", text)
        self.assertEqual(path.stat().st_mtime_ns, before)
        self.assertFalse(self.user.exists())

    def test_failed_service_stays_visible(self):
        broken = self.setup.return_value[0]
        broken.update(status="error", detail="Disabled", fix="Ask an administrator.")
        text = self.invoke("doctor", expected=1)
        self.assertIn(broken["name"], text)
        self.assertIn(broken["fix"], text)
        self.assertNotIn("vp cpu --plan", text)
