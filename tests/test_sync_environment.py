"""Execute the shared launch script with an instrumented installer."""

import os
import subprocess
import tempfile
import unittest
from pathlib import Path

SYNC = Path(__file__).resolve().parents[1] / "vp/scripts/sync_environment.sh"
INSTALL = """
echo "${UV_OFFLINE:-online}" >> attempts
echo "Building project..." >&2
if [[ $FAIL == always || ${UV_OFFLINE:-} == 1 && $FAIL == offline ]]; then
    echo "Install failed" >&2
    exit 7
fi
"""


class CachePolicy(unittest.TestCase):
    def test_attempts_and_diagnostics(self):
        for match, failure, attempts in (
            ("exact", "", ["1"]),
            ("exact", "offline", ["1", "online"]),
            ("exact", "always", ["1", "online"]),
            ("compatible", "offline", ["1", "online"]),
            ("compatible", "always", ["1", "online"]),
            ("fallback", "", ["online"]),
        ):
            with (
                self.subTest(match=match, failure=failure),
                tempfile.TemporaryDirectory() as root,
            ):
                env = dict(os.environ, FAIL=failure, HOME=root)
                env.pop("UV_OFFLINE", None)
                result = subprocess.run(
                    ["bash", SYNC, match, "bash", "-c", INSTALL],
                    cwd=root,
                    check=False,
                    env=env,
                    capture_output=True,
                    text=True,
                )
                self.assertEqual(
                    Path(root, "attempts").read_text().splitlines(), attempts
                )
                self.assertEqual(result.returncode == 0, failure != "always")
                self.assertEqual(
                    "Environment ready" in result.stdout, failure != "always"
                )
                self.assertEqual("Install failed" in result.stderr, failure == "always")
                self.assertEqual(
                    "Synchronizing missing locked Python packages." in result.stderr,
                    len(attempts) == 2,
                )

    def test_unknown_match_stops_before_installer(self):
        with tempfile.TemporaryDirectory() as root:
            result = subprocess.run(
                ["bash", SYNC, "unverified", "bash", "-c", INSTALL],
                cwd=root,
                check=False,
                capture_output=True,
                text=True,
            )
            self.assertEqual(result.returncode, 2)
            self.assertFalse(Path(root, "attempts").exists())
