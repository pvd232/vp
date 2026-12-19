"""Verify the package's entry point and reject incomplete worker installations."""

import io
import json
import sys
import tempfile
import tomllib
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest.mock import patch

from dgcloud import __version__, cli, worker

ROOT = Path(__file__).resolve().parents[1]


class Distribution(unittest.TestCase):
    def test_entry_point(self):
        """The public tool and its standalone worker report the package version."""
        project = tomllib.loads((ROOT / "pyproject.toml").read_text())["project"]
        self.assertEqual(project["name"], "vp")
        self.assertEqual(project["scripts"], {"vp": "dgcloud.cli:entrypoint"})
        self.assertEqual(project["version"], __version__)
        self.assertEqual(project["license"], "MIT")
        self.assertIn("MIT License", (ROOT / "LICENSE").read_text())
        out = io.StringIO()
        with (
            patch.object(sys, "argv", ["vp", "--version"]),
            redirect_stdout(out),
            self.assertRaises(SystemExit) as result,
        ):
            cli.entrypoint()
        self.assertEqual(result.exception.code, 0)
        self.assertEqual(out.getvalue(), f"vp {__version__}\n")

    def test_reject_missing_resources(self):
        """A missing workflow blocks packaging before any worker can start."""
        with tempfile.TemporaryDirectory() as name:
            root = Path(name).resolve()
            for resource in worker.tools():
                if resource != "dgcloud/nat.yaml":
                    path = root / resource
                    path.parent.mkdir(parents=True, exist_ok=True)
                    path.touch()
            with (
                patch.object(worker, "ROOT", root),
                self.assertRaisesRegex(ValueError, "dgcloud/nat.yaml"),
            ):
                worker.package(root)

    def test_runtime_errors(self):
        """Return one JSON error for a failed query and concise text for a person."""
        for flags in ([], ["--json"]):
            output, errors = io.StringIO(), io.StringIO()
            with (
                self.subTest(flags=flags),
                patch.object(sys, "argv", ["vp", "cost", *flags]),
                patch.object(
                    cli, "dispatch", side_effect=RuntimeError("Price unavailable")
                ),
                redirect_stdout(output),
                redirect_stderr(errors),
                self.assertRaises(SystemExit) as result,
            ):
                cli.entrypoint()
            if flags:
                self.assertEqual(result.exception.code, 1)
                self.assertEqual(
                    json.loads(output.getvalue()), {"error": "Price unavailable"}
                )
            else:
                self.assertEqual(result.exception.code, "Price unavailable")
                self.assertFalse(output.getvalue())

    def test_narrow_help(self):
        """Wrap descriptions and keep examples copyable on a small screen."""
        with patch.dict("os.environ", COLUMNS="54"):
            parser, _ = cli.parse_cli(["cpu"])
            page = parser.format_help()
        self.assertIn("vp help image inspect", page)
        self.assertLessEqual(max(map(len, page.splitlines())), 54)
