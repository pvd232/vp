"""Keep the read-only live acceptance matrix aligned with the real CLI."""

import shlex
import unittest

from tools.check_live_cli import cases
from vp.cli import parse_cli


class LiveMatrix(unittest.TestCase):
    def test_all_cases_parse(self):
        commands = set(cases("us-west4", "asia-east1", "vp-cpu-1-2", "vp-gpu-1-2"))
        for command in commands:
            with self.subTest(command=command):
                parse_cli(shlex.split(command))

    def test_mutations_are_previews(self):
        for command in cases("us-west4", "asia-east1", "vp-cpu-1-2", "vp-gpu-1-2"):
            tokens = shlex.split(command)
            with self.subTest(command=command):
                self.assertNotIn(tokens[0], {"stop", "start", "release", "ssh"})
                if tokens[1:2] == ["list"]:
                    self.assertIn(tokens[0], {"account", "project", "region", "zone", "cpu", "gpu", "target", "access", "tunnel", "restore", "bucket", "image", "nat"})
                    continue
                if tokens[0] in {"init", "cpu", "gpu", "scp", "renew", "save"}:
                    self.assertIn("--plan", tokens)
                if tokens[0] in {"bucket", "image", "nat"} and tokens[1] in {
                    "create", "update", "delete", "build", "prune", "setup"
                }:
                    self.assertIn("--plan", tokens)
