"""Help must finish before cloud access, even for destructive subcommands."""

import argparse
import io
import os
import runpy
import shlex
import subprocess
import sys
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest.mock import patch

from vp import __version__, cloud, config, progress
from vp.examples import EXAMPLES

CLI = Path(__file__).resolve().parents[1] / "vp/cli.py"


def commands(parser, path=()):
    """Walk the actual parser tree so new commands and aliases enter the suite."""
    yield path, parser
    for name, child in parser.operations.items():
        yield from commands(child, (*path, name))
    for action in parser._actions:
        if isinstance(action, argparse._SubParsersAction):
            for name, child in action.choices.items():
                yield from commands(child, (*path, name))


class VpHelpTests(unittest.TestCase):
    """Exercise help through the same entry point as ordinary commands."""

    def setUp(self):
        """Isolate interpreter state altered by the command-line executable."""
        self.enterContext(patch("os.umask"))
        self.enterContext(patch.object(sys, "path", sys.path.copy()))

    def invoke(self, *args, code=0):
        """Capture help while forbidding configuration lookup or cloud access."""
        out, err = io.StringIO(), io.StringIO()
        with (
            patch.object(sys, "argv", ["vp", *args]),
            patch.object(
                config, "resolve", side_effect=AssertionError("configuration")
            ),
            patch.object(cloud, "Cloud", side_effect=AssertionError("authentication")),
            patch.object(subprocess, "Popen", side_effect=AssertionError("subprocess")),
            patch.object(
                progress, "reporting", side_effect=AssertionError("cloud access")
            ),
            redirect_stdout(out),
            redirect_stderr(err),
            self.assertRaises(SystemExit) as stopped,
        ):
            runpy.run_path(str(CLI), run_name="__main__")
        self.assertEqual(stopped.exception.code, code)
        if code:
            return err.getvalue()
        self.assertEqual(err.getvalue(), "")
        return out.getvalue()

    def test_overview(self):
        """All root help forms show both onboarding and the first launch."""
        overview = self.invoke("help")
        for args in ([], ["-h"], ["--help"]):
            self.assertEqual(self.invoke(*args), overview)
        self.assertNotIn("{", overview)
        self.assertIn("vp help COMMAND", overview)
        for command in (
            "init",
            "doctor",
            "cpu --spot --duration 8h",
            "gpu --spot --duration 4h",
            "save gpu --plan",
            "release gpu",
            "restore list",
            "cpu --restore",
            "--version",
        ):
            self.assertIn("  vp " + command, overview)

    def test_version(self):
        """Version lookup is available even before the first initialization."""
        self.assertEqual(self.invoke("--version"), f"vp {__version__}\n")

    def test_renew_replaces_top_level_update(self):
        """The lease command is renew; bucket update repairs access."""
        self.assertIn("usage: vp renew ", self.invoke("renew", "--help"))
        self.assertIn("Unknown command 'update'", self.invoke("update", "--help", code=2))
        self.assertIn("invalid choice", self.invoke("image", "update", "--help", code=2))
        self.assertIn("usage: vp bucket update ", self.invoke("bucket", "update", "--help"))

    def test_registered_commands_and_help_forms(self):
        """Every command, alias and public flag belongs in a runnable example."""
        root, _ = runpy.run_path(str(CLI))["parse_cli"](["cpu"])
        pages = list(commands(root))
        topics = set()
        for path, parser in pages:
            with self.subTest(path=path):
                page = self.invoke(*path, "--help")
                self.assertIn("usage: " + parser.prog + " ", page)
                self.assertIn("\nExamples\n", page)
                self.assertEqual(self.invoke(*path, "-h"), page)
                for i in range(len(path) + 1):
                    self.assertEqual(self.invoke(*path[:i], "help", *path[i:]), page)
                if len(path) == 1:
                    self.assertIn(f"  {path[0]} ", root.format_help())
                topic = parser.prog.partition(" ")[2]
                topics.add(topic)
                examples = EXAMPLES[topic]
                names = {name for name, child in pages if child is parser}
                covered = set()
                shown = set()
                for command, note in examples:
                    self.assertTrue(note.strip(), f"Explain {command}")
                    self.assertIn("  vp " + command, page)
                    words = shlex.split(command)
                    if not path and not words[0].startswith("-"):
                        # Command-specific flags cannot cover global options.
                        continue
                    name = tuple(words[: len(path)])
                    if name in names:
                        covered.add(name)
                        shown.update(words[len(path) :])
                self.assertIn(path, covered, "Missing an example of this command")
                options = set()
                for action in parser._actions:
                    if action.help != argparse.SUPPRESS and action.dest != "help":
                        options.update(action.option_strings)
                self.assertFalse(
                    options - shown, f"Missing option examples: {options - shown}"
                )
        self.assertEqual(topics, set(EXAMPLES))

    def test_doctor_examples_cover_every_diagnostic(self):
        """Show both the full read-only check and each individual scope."""
        examples = [shlex.split(command) for command, _ in EXAMPLES["doctor"]]
        self.assertIn(["doctor"], examples)
        topics = {
            words[1]
            for words in examples
            if len(words) > 1 and not words[1].startswith("-")
        }
        self.assertEqual(topics, {"gcp", "git", "network", "viper", "image"})

    def test_invalid_commands_and_regions(self):
        """Reject invalid URL path components before looking up credentials."""
        for args in (
            ["nat", "inspect", "../us-west4"],
            ["cpu", "--region", "../us-west4"],
            ["gpu", "--region", "../us-west4"],
            ["spot", "gpu", "--region", "../us-west4", "--json"],
            ["image", "build", ".", "--region", "../us-west4", "--plan"],
            ["image", "build", ".", "--region", "../us-west4"],
            ["image", "build", ".", "--region", "../us"],
        ):
            with self.subTest(args=args):
                self.assertIn("Expected a location identifier", self.invoke(*args, code=2))
        parse = runpy.run_path(str(CLI))["parse_cli"]
        for region in ("us", "us-west4", "future-region99"):
            _, args = parse(["spot", "gpu", "--region", region])
            self.assertEqual(args.region, region)
        for name in ("launch-now", "bogus"):
            self.assertIn("Unknown command", self.invoke(name, code=2))
        self.assertIn(
            "--unknown-option",
            self.invoke("cpu", "--bare", "--unknown-option", "demo", code=2),
        )
        for name in ("nat", "image"):
            self.assertIn("bogus", self.invoke("help", name, "bogus", code=2))

    def test_width_and_command_specific_examples(self):
        """Cost help stays readable without unrelated commands or options."""
        for width in ("52", "120"):
            with patch.dict(os.environ, {"COLUMNS": width}):
                cost = self.invoke("help", "cost")
                self.assertIn("vp cost cpu gpu --duration 2h", cost)
                self.assertIn("vp cost gpu --duration 30m", cost)
                self.assertNotIn("vp release", cost)
                self.assertTrue(
                    all(len(line) <= int(width) for line in cost.splitlines())
                )
        self.assertNotIn("--flex", self.invoke("cpu", "help"))
        self.assertIn("--wait", self.invoke("gpu", "help"))

    def test_narrow_terminal_keeps_examples_copyable(self):
        """A user can paste each displayed command into a 60-column shell."""
        root, _ = runpy.run_path(str(CLI))["parse_cli"](["cpu"])
        with patch.dict(os.environ, {"COLUMNS": "60"}):
            for path, parser in commands(root):
                with self.subTest(path=path):
                    examples = parser.format_help().split("\nExamples\n", 1)[1]
                    for line in examples.splitlines():
                        self.assertLessEqual(len(line), 60, line)

    def test_plan_is_the_only_preview_flag(self):
        """Preview flags are consistent across setup and provisioning."""
        parse = runpy.run_path(str(CLI))["parse_cli"]
        for args in (
            ["init"],
            ["restore"],
            ["save", "gpu"],
            ["cpu"],
            ["gpu", "--duration", "1h"],
            ["nat", "setup"],
            ["image", "build", "."],
        ):
            help_text = self.invoke(*args, "--help")
            self.assertIn("--plan", help_text)
            self.assertNotIn("--plan-only", help_text)
            self.assertFalse(parse(args)[1].plan)
            self.assertTrue(parse([*args, "--plan"])[1].plan)
            self.assertIn("--plan-only", self.invoke(*args, "--plan-only", code=2))

    def test_reject_removed_options(self):
        """Old preview flags and abbreviated spellings fail before account lookup."""
        for args in (
            ["save", "--dry-run"],
            ["save", "gpu", "--dry-run"],
            ["save", "--pla"],
            ["cpu", "--plan-only"],
            ["gpu", "--plan-only"],
            ["status", "--js"],
            ["time", "--js"],
            ["cost", "--js"],
        ):
            with self.subTest(args=args):
                self.assertIn(args[-1], self.invoke(*args, code=2))
        for topic in ("save", "release"):
            self.assertNotIn("--dry-run", self.invoke(topic, "--help"))

    def test_aliases_and_errors(self):
        """Expand help before command-specific validation."""
        self.assertEqual(
            self.invoke("spot", "gpu", "help"), self.invoke("help", "spot")
        )
        self.assertIn("vp help", self.invoke("help", "bogus", code=2))
        self.assertIn("bogus", self.invoke("doctor", "bogus", code=2))
