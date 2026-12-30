"""Sparse CLI updates from the latest observation, without extra cloud requests."""

import os
import re
import signal
import subprocess
import sys
import tempfile
import time
from contextlib import contextmanager, nullcontext, suppress
from threading import Event, Lock, Thread


class Reporter:
    def __init__(self, message):
        self.started = self.last = time.monotonic()
        self.current = (message, "")
        self.terminal = Lock()
        self.shown = ("", "")
        self.stages = None
        self.setup_log = None

    def tick(self, now):
        message, detail = self.current
        # The installer publishes a phase, never its own elapsed time.
        path = self.stages
        if path is not None:
            with suppress(OSError):
                phase = path.read_text(errors="replace").strip()
                if phase:
                    message, _, detail = phase.partition("\t")
        log = self.setup_log
        if log is not None:
            with suppress(OSError, ValueError):
                # pread leaves the installer's append offset untouched.
                fd = log.fileno()
                tail = os.pread(fd, 65536, max(0, os.fstat(fd).st_size - 65536))
                phases = re.findall(
                    r"^VP_STAGE ([A-Za-z0-9 ./·_-]{1,140})\r?\n",
                    tail.decode(errors="replace"),
                    re.MULTILINE,
                )
                if phases:
                    message, _, detail = phases[-1].partition(" · ")
        elapsed = int(now - self.started)
        # A new phase is more useful than a changing percentage or a heartbeat.
        if message != self.shown[0]:
            interval = 5
        elif detail != self.shown[1]:
            interval = 12
        else:
            interval = 25 if elapsed < 120 else 60
        if not message or now - self.last < interval:
            return
        self.last, self.shown = now, (message, detail)
        suffix = f" · {detail}" if detail else ""
        print(f"[{elapsed}s] {message}{suffix}", file=sys.stderr, flush=True)

    def run(self, stop):
        while not stop.wait(1):
            # A missed tick is obsolete once the user answers the prompt.
            if self.terminal.acquire(blocking=False):
                try:
                    self.tick(time.monotonic())
                finally:
                    self.terminal.release()


_active = None


@contextmanager
def reporting(message):
    """Enable updates for the CLI only. The preemption service stays silent."""
    global _active
    reporter = Reporter(message)
    stop = Event()
    thread = Thread(target=reporter.run, args=(stop,), daemon=True)
    thread.start()
    _active = reporter
    try:
        yield
    finally:
        _active = None
        stop.set()
        thread.join()


def pause():
    """Give interactive prompts exclusive use of the terminal."""
    return _active.terminal if _active else nullcontext()


def stage(message, observation=""):
    if _active:
        _active.current = (message, observation)


def detail(value):
    if _active:
        _active.current = (_active.current[0], value)


_SUMMARY = (
    "Environment ready",
    "Libraries · ",
    "VIPER bucket · gs://",
    "VIPER · ",
    "Automatic saves · ",
    "WARNING:",
    "Warning:",
    "Cache unavailable.",
    "Retrying Python setup ",
)


def _signal_setup_group(process, signum):
    """Let macOS reap exited group members before retrying a denied signal."""
    deadline = time.monotonic() + 1
    while True:
        try:
            os.killpg(process.pid, signum)
            return
        except ProcessLookupError:
            return
        except PermissionError:
            # Darwin can return EPERM while the group contains only zombies.
            if sys.platform != "darwin":
                raise
            process.poll()
            if time.monotonic() >= deadline:
                raise
            time.sleep(0.05)


def _stop_setup(process, isolated):
    # Give the installation script time to run its EXIT trap before rollback.
    if isolated:
        _signal_setup_group(process, signal.SIGTERM)
    else:
        process.terminate()
    with suppress(subprocess.TimeoutExpired):
        process.wait(timeout=5)
    if isolated:
        _signal_setup_group(process, signal.SIGKILL)
    elif process.returncode is None:
        process.kill()
    process.wait()


def run_git(argv, repo, *, idle=180, env=None):
    """Let clone/fetch run while Git reports progress or the incoming pack grows."""
    with (
        tempfile.TemporaryFile() as log,
        subprocess.Popen(argv, stderr=log, start_new_session=True, env=env) as process,
    ):
        last = time.monotonic()
        activity = (0, 0)
        try:
            while process.poll() is None:
                try:
                    process.wait(timeout=min(1, idle / 4))
                    break
                except subprocess.TimeoutExpired:
                    pass
                # Git can be quiet while writing a single large object.
                size = 0
                for path in (repo / "objects/pack").glob("tmp_*"):
                    with suppress(FileNotFoundError):
                        size += path.stat().st_size
                current = os.fstat(log.fileno()).st_size, size
                if current != activity:
                    activity = current
                    last = time.monotonic()
                elif time.monotonic() - last >= idle:
                    raise RuntimeError(f"Git transfer stalled for {idle} seconds")
            if process.returncode:
                log.seek(0)
                for line in log:
                    sys.stderr.write(line.split(b"\r")[-1].decode(errors="replace"))
                raise subprocess.CalledProcessError(process.returncode, "Git transfer")
        except BaseException:
            _stop_setup(process, True)
            raise


def run_setup(
    argv, *, verbose=False, stages=None, timeout=1200, start_new_session=True, **kwargs
):
    """Keep setup output private until failure or --verbose. Return receipt lines.

    Interactive key preparation keeps the controlling terminal. Other steps run
    in their own session so an interrupt also stops parallel setup commands.
    """
    reporter = _active
    summary = []
    with tempfile.TemporaryFile(mode="w+t", encoding="utf-8", errors="replace") as log:
        success = False
        if reporter:
            reporter.stages = stages
            reporter.setup_log = log
        try:
            with subprocess.Popen(
                argv,
                stdout=log,
                stderr=subprocess.STDOUT,
                start_new_session=start_new_session,
                **kwargs,
            ) as process:
                try:
                    status = process.wait(timeout=timeout)
                    # SSH arguments can include a complete bootstrap script.
                    if status:
                        raise subprocess.CalledProcessError(status, "worker setup")
                except BaseException:
                    # Parallel installers can outlive an unsuccessful script.
                    _stop_setup(process, start_new_session)
                    raise
                success = True
        except subprocess.TimeoutExpired:
            raise subprocess.TimeoutExpired("worker setup", timeout) from None
        finally:
            if reporter:
                reporter.stages = None
                reporter.setup_log = None
            log.seek(0)
            for line in log:
                if any(
                    key in line for key in ("ssh-ed25519 ", "ssh-rsa ", "ecdsa-sha2-")
                ):
                    continue
                if verbose or (not success and not line.startswith("VP_STAGE ")):
                    sys.stderr.write(line)
                if success and line.startswith(_SUMMARY):
                    summary.append(line.rstrip())
    return list(dict.fromkeys(summary))
