"""Check save selection and guard against accidental bare launches."""

import io
import runpy
import sys
import unittest
from contextlib import redirect_stderr
from pathlib import Path
from unittest.mock import patch

from vp import config, onboarding, restore

CLI = Path(__file__).resolve().parents[1] / "vp/cli.py"


class RestoreCLI(unittest.TestCase):
    def setUp(self):
        self.enterContext(patch.object(sys, "path", sys.path.copy()))
        self.enterContext(patch("subprocess.Popen", side_effect=AssertionError("I/O")))
        self.repo = Path("/projects/demo")
        self.repository = self.enterContext(
            patch.object(onboarding, "repository", return_value=self.repo)
        )
        self.settings = self.enterContext(patch.object(config, "resolve"))
        self.client = self.enterContext(patch("vp.cloud.Cloud"))
        self.run_restore = self.enterContext(patch.object(restore, "run"))
        self.cli = runpy.run_path(str(CLI))

    def invoke(self, *words):
        parser, args = self.cli["parse_cli"](list(words))
        return self.cli["dispatch"](parser, args)

    def test_restore_dispatch(self):
        """An inferred checkout and the configured project apply to every mode."""
        for words, selector in (
            ([], "latest"),
            (["list", "--json"], "latest"),
            (["01987abc4321", "--plan", "--json"], "01987abc4321"),
        ):
            with self.subTest(words=words):
                self.run_restore.reset_mock()
                self.invoke("restore", *words, "--gcp", "research-lab")
                self.settings.assert_called_with(
                    gcp_project="research-lab", repository=self.repo, discover=True
                )
                self.run_restore.assert_called_once()
                client, repo, args = self.run_restore.call_args.args
                self.assertIs(client, self.client.return_value)
                self.assertEqual(repo, self.repo)
                self.assertEqual(args.selector, selector)
                self.assertEqual(args.list, "list" in words)
                self.assertEqual(args.plan, "--plan" in words)
                self.assertEqual(args.json, "--json" in words)

    def assert_usage_error(self, *words):
        with (
            redirect_stderr(io.StringIO()) as output,
            self.assertRaises(SystemExit) as stop,
        ):
            self.invoke(*words)
        self.assertEqual(stop.exception.code, 2)
        self.assertIn("restore", output.getvalue())
        self.client.assert_not_called()
        self.settings.assert_not_called()
        self.run_restore.assert_not_called()

    def test_all_outside_checkout(self):
        self.repository.return_value = None
        self.invoke("restore", "list", "--all")
        self.assertTrue(self.run_restore.call_args.args[2].all)
        self.assertIsNone(self.run_restore.call_args.args[1])

    def test_reject_bare_restore(self):
        """Requesting a save must never silently provision an empty worker."""
        for kind in ("cpu", "gpu"):
            with self.subTest(kind=kind):
                self.assert_usage_error(kind, "--bare", "--restore")
                self.assert_usage_error(kind, "--restore", "01987abc4321", "--bare")
        self.repository.return_value = None
        self.assert_usage_error("cpu", "--restore")
        self.assert_usage_error("gpu", "--duration", "4h", "--restore")
        self.assert_usage_error("restore")

    def test_reject_contradictory_list_options(self):
        self.assert_usage_error("restore", "list", "01987abc4321")
        self.assert_usage_error("restore", "list", "--plan")
