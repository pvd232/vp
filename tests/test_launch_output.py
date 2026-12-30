"""Exercise the installer boundary without connecting to a worker."""

import io
import os
import select
import signal
import subprocess
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest.mock import Mock, call, patch

from vp import progress

SYNC = Path(__file__).resolve().parents[1] / "vp/scripts/sync_environment.sh"


class SetupOutput(unittest.TestCase):
    def test_git_progress_and_pack_writes_extend_the_deadline(self):
        with tempfile.TemporaryDirectory() as directory:
            repo = Path(directory)
            pack = repo / "objects/pack/tmp_pack_test"
            pack.parent.mkdir(parents=True)
            # Each phase exceeds the deadline, first with CR-only progress,
            # then with silent pack growth.
            progress.run_git(
                [
                    "bash",
                    "-c",
                    """
                    for i in {1..8}; do printf '%s\\r' "$i" >&2; sleep .1; done
                    for i in {1..8}; do echo "$i" >> "$1"; sleep .1; done
                """,
                    "git",
                    str(pack),
                ],
                repo,
                idle=0.6,
            )

    def test_git_stall_stops_the_process_group_and_preserves_native_failures(self):
        with tempfile.TemporaryDirectory() as directory:
            repo = Path(directory)
            with patch.object(os, "killpg", wraps=os.killpg) as stop:
                with self.assertRaisesRegex(RuntimeError, "stalled"):
                    progress.run_git(["bash", "-c", "sleep 60 & wait"], repo, idle=0.2)
                self.assertEqual(stop.call_args_list[0].args[1], signal.SIGTERM)
            with (
                redirect_stderr(io.StringIO()) as err,
                self.assertRaises(subprocess.CalledProcessError) as failure,
            ):
                progress.run_git(
                    ["bash", "-c", "echo fatal: denied >&2; exit 128"], repo
                )
            self.assertEqual(failure.exception.returncode, 128)
            self.assertEqual(err.getvalue(), "fatal: denied\n")

    def test_receipt_is_independent_of_verbose_and_stdout_stays_clean(self):
        script = """
        echo 'Reading package lists...'
        echo 'npm notice' >&2
        echo 'ssh-ed25519 fixture'
        echo 'Environment ready · 118 packages'
        echo 'Environment ready · 118 packages'
        echo 'Warning: cache expired' >&2
        """
        for verbose in (False, True):
            with (
                self.subTest(verbose=verbose),
                redirect_stdout(io.StringIO()) as out,
                redirect_stderr(io.StringIO()) as err,
            ):
                lines = progress.run_setup(["bash", "-c", script], verbose=verbose)
                self.assertEqual(
                    lines,
                    [
                        "Environment ready · 118 packages",
                        "Warning: cache expired",
                    ],
                )
                self.assertEqual(out.getvalue(), "")
                self.assertNotIn("fixture", err.getvalue())
                self.assertEqual("npm notice" in err.getvalue(), verbose)
                self.assertEqual("Reading package lists" in err.getvalue(), verbose)

    def test_failure_shows_diagnostics_once_without_ssh_payload(self):
        for verbose in (False, True):
            with self.subTest(verbose=verbose), redirect_stderr(io.StringIO()) as err:
                with self.assertRaises(subprocess.CalledProcessError) as failure:
                    progress.run_setup(
                        [
                            "bash",
                            "-c",
                            "echo building; echo 'installation failed' >&2; exit 17",
                            "private-arg",
                        ],
                        verbose=verbose,
                    )
                self.assertEqual(failure.exception.returncode, 17)
                self.assertNotIn("private-arg", str(failure.exception))
                self.assertEqual(err.getvalue(), "building\ninstallation failed\n")

    def test_failed_script_stops_parallel_installers(self):
        # An inherited writer keeps the pipe open until the last child exits.
        reader, writer = os.pipe()
        with os.fdopen(reader, "rb") as pipe:
            with (
                os.fdopen(writer, "wb"),
                self.assertRaises(subprocess.CalledProcessError) as failure,
            ):
                progress.run_setup(
                    ["bash", "-c", "trap '' HUP TERM; sleep 5 & exit 17"],
                    pass_fds=(writer,),
                )
            self.assertEqual(failure.exception.returncode, 17)
            self.assertTrue(select.select([pipe], [], [], 1)[0], "installer survived")
            self.assertEqual(pipe.read(), b"")

    def test_timeout_stops_group_and_replays_private_log(self):
        with (
            patch.object(os, "killpg", wraps=os.killpg) as stop,
            redirect_stderr(io.StringIO()) as err,
        ):
            with self.assertRaises(subprocess.TimeoutExpired) as failure:
                progress.run_setup(
                    ["bash", "-c", "echo starting; sleep 60 & wait", "private-arg"],
                    timeout=1,
                )
            self.assertEqual(stop.call_args_list[0].args[1], signal.SIGTERM)
            self.assertNotIn("private-arg", str(failure.exception))
            self.assertIn("starting", err.getvalue())

    def test_busy_terminal_drops_pending_tick(self):
        reporter = progress.Reporter("Checking Google Cloud access")
        stop = Mock()
        stop.wait.side_effect = [False, True]
        with patch.object(reporter, "tick") as tick, reporter.terminal:
            reporter.run(stop)
            tick.assert_not_called()
        stop.wait.side_effect = [False, True]
        with patch.object(reporter, "tick") as tick:
            reporter.run(stop)
            tick.assert_called_once()

    def test_macos_cleanup_reaps_before_retrying_denied_group_signal(self):
        for denied_signal in (signal.SIGTERM, signal.SIGKILL):
            process = Mock(pid=123)
            denied = PermissionError("group has only exited members")
            responses = [denied, None, None]
            expected = [signal.SIGTERM, signal.SIGTERM, signal.SIGKILL]
            if denied_signal == signal.SIGKILL:
                responses = [None, denied, ProcessLookupError()]
                expected = [signal.SIGTERM, signal.SIGKILL, signal.SIGKILL]
            with (
                self.subTest(signal=denied_signal),
                patch.object(progress.sys, "platform", "darwin"),
                patch.object(os, "killpg", side_effect=responses) as stop,
                patch.object(progress.time, "sleep"),
            ):
                progress._stop_setup(process, True)
            process.poll.assert_called_once_with()
            self.assertEqual(stop.call_args_list, [call(123, sig) for sig in expected])
            self.assertEqual(process.wait.call_args_list, [call(timeout=5), call()])

    def test_macos_cleanup_preserves_persistent_permission_failure(self):
        process = Mock(pid=123)
        denied = PermissionError("live process remains inaccessible")
        with (
            patch.object(progress.sys, "platform", "darwin"),
            patch.object(os, "killpg", side_effect=denied) as stop,
            patch.object(progress.time, "monotonic", side_effect=[0, 0.5, 1]),
            patch.object(progress.time, "sleep"),
            self.assertRaises(PermissionError) as failure,
        ):
            progress._stop_setup(process, True)
        self.assertIs(failure.exception, denied)
        self.assertEqual(stop.call_count, 2)
        process.wait.assert_not_called()

    def test_other_platform_cleanup_preserves_permission_failure(self):
        process = Mock(pid=123)
        denied = PermissionError("live process remains inaccessible")
        with (
            patch.object(progress.sys, "platform", "linux"),
            patch.object(os, "killpg", side_effect=denied) as stop,
            patch.object(progress.time, "sleep") as sleep,
            self.assertRaises(PermissionError) as failure,
        ):
            progress._stop_setup(process, True)
        self.assertIs(failure.exception, denied)
        stop.assert_called_once_with(123, signal.SIGTERM)
        process.poll.assert_not_called()
        sleep.assert_not_called()

    def test_phase_file_uses_launch_clock_and_stops_after_setup(self):
        # Keep simulated ticks exactly representable at whole-second boundaries.
        start = 100.0
        with patch.object(progress.time, "monotonic", return_value=start):
            reporter = progress.Reporter("Allocating")
        spawn = subprocess.Popen
        with (
            tempfile.TemporaryDirectory() as tmp,
            redirect_stderr(io.StringIO()) as err,
        ):
            path = Path(tmp) / "phase"
            path.write_text("Waiting for SSH\tattempt 1/12\n")

            def install(*args, **kwargs):
                reporter.tick(start + 35)
                return spawn(*args, **kwargs)

            reporter.tick(start + 10)
            with (
                patch.object(progress, "_active", reporter),
                patch.object(subprocess, "Popen", install),
            ):
                progress.run_setup(["true"], stages=path)
                progress.stage("Verifying SSH")
                reporter.tick(start + 45)
            self.assertEqual(
                err.getvalue().splitlines(),
                [
                    "[10s] Allocating",
                    "[35s] Waiting for SSH · attempt 1/12",
                    "[45s] Verifying SSH",
                ],
            )

    def test_verbose_locked_sync_and_preserved_installer_status(self):
        for status in (0, 7):
            with self.subTest(status=status), tempfile.TemporaryDirectory() as tmp:
                result = subprocess.run(
                    [
                        "bash",
                        SYNC,
                        "compatible",
                        "bash",
                        "-c",
                        f"echo syncing; exit {status}",
                    ],
                    env=dict(os.environ, VP_VERBOSE="1"),
                    cwd=tmp,
                    check=False,
                    capture_output=True,
                    text=True,
                )
                self.assertEqual(result.returncode, status)
                self.assertEqual(
                    result.stderr,
                    "syncing\n"
                    if status == 0
                    else "syncing\nSynchronizing missing locked Python packages.\nsyncing\n",
                )
