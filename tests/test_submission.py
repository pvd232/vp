"""Run the SSH command locally against a temporary worker checkout."""

import io
import json
import os
import socket
import subprocess
import sys
import tempfile
import unittest
from contextlib import redirect_stderr
from pathlib import Path
from unittest.mock import patch

from vp import cli, submission


class SubmissionTests(unittest.TestCase):
    def test_account_in_workload_is_literal(self):
        for launch in (["--run", "train.py"], ["--run=train.py"]):
            _, args = cli.parse_cli(["gpu", ".", *launch, "--account", "guest"])
            self.assertFalse(hasattr(args, "profile_override"))
            self.assertEqual(args.run, ["train.py", "--account", "guest"])

    def test_rejects_unsafe_scripts(self):
        for argv in (
            None,
            [],
            "",
            ["-c"],
            ["../x.py"],
            ["/x.py"],
            ["d/../x.py"],
            ["x.sh"],
            ["-h.py"],
            ["x.py", "a\0b"],
        ):
            with self.subTest(argv=argv), self.assertRaises(ValueError):
                submission.validate(argv)

    def setUp(self):
        home = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.root = home / "projects/demo"
        (self.root / ".venv/bin").mkdir(parents=True)
        (self.root / ".venv/bin/python").symlink_to(sys.executable)
        tools = home / "tools/vp"
        tools.mkdir(parents=True)
        (tools / "launch-project").write_text("demo\n")
        (tools / "launch-stage").write_text("test-bucket\nrepo\n")
        self.host = ({"name": socket.gethostname().split(".")[0]}, ["ssh"], ["-T"])
        run = subprocess.run

        def local(argv, **kwargs):
            self.assertEqual(argv[0], "ssh")
            self.assertEqual(argv[-1], "-T")
            self.assertNotIn("private_arg", argv[1])
            return run(
                ["sh", "-c", argv[1].removeprefix("--command=")],
                env={**os.environ, "HOME": str(home)},
                **kwargs,
            )

        self.enterContext(patch.object(subprocess, "run", local))
        self.stderr = self.enterContext(redirect_stderr(io.StringIO()))

    def test_arguments_are_literal_and_output_stays_off_launcher(self):
        (self.root / "train.py").write_text(
            "import json, os, sys\n"
            "from pathlib import Path\n"
            "print('private_arg' * 10000, file=sys.stderr)\n"
            "Path('result').write_text(json.dumps([os.environ['VIPER_STAGING_BUCKET'], *sys.argv[1:]]))\n"
        )
        args = ["--seed", "private_arg", "$(touch leak)", "a'b\nc", ""]
        submission.execute(self.host, "demo", ["train.py", *args])
        self.assertEqual(
            json.loads((self.root / "result").read_text()), ["test-bucket", *args]
        )
        self.assertFalse((self.root / "leak").exists())
        self.assertNotIn("private_arg", self.stderr.getvalue())

    def test_failure_and_symlink_abort(self):
        script = self.root / "train.py"
        script.write_text("raise SystemExit(3)")
        with self.assertRaisesRegex(RuntimeError, "exit 3"):
            submission.execute(self.host, "demo", ["train.py"])
        script.unlink()
        outside = self.root.parent / "outside.py"
        outside.write_text("raise SystemExit(0)")
        script.symlink_to(outside)
        with self.assertRaisesRegex(RuntimeError, "release skipped"):
            submission.execute(self.host, "demo", ["train.py"])
