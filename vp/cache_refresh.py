"""Refresh the exact environment cache in a detached, identity-pinned job."""

import base64
import fcntl
import hashlib
import json
import os
import shutil
import subprocess
import sys
import tempfile
from dataclasses import asdict
from pathlib import Path

from . import config, progress, project, worker
from .cloud import Cloud

STATE = Path.home() / ".local/state/vp/cache-refresh"


def schedule(cloud, source, selection, region, *, with_tunnel, nat):
    """Hand frozen inputs to one background builder per cache identity."""
    expected = selection["expected"]
    key = hashlib.sha256(
        json.dumps([cloud.project, cloud.account, expected]).encode()
    ).hexdigest()[:24]
    job = None
    try:
        STATE.mkdir(mode=0o700, parents=True, exist_ok=True)
        log = STATE / (key + ".log")
        lock = os.open(
            STATE / (key + ".lock"), os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600
        )
        try:
            try:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                print(
                    f"Environment cache refresh already running · {expected}\n  Log  {log}",
                    file=sys.stderr,
                )
                return
            job = Path(tempfile.mkdtemp(prefix="vp-refresh-"))
            if source.bundle.is_file():
                os.link(source.bundle, job / "source.bundle")
            else:
                # The worker fetched directly. Hand off the detached bare clone
                # so only the image job materializes its own offline inputs.
                (source.bundle.parent / "source").rename(job / "source")
            settings = asdict(cloud.settings)
            settings["profile"] = (
                str(settings["profile"]) if settings["profile"] else None
            )
            request = {
                "settings": settings,
                "expected": expected,
                "name": source.name,
                "branch": source.branch,
                "revision": source.revision,
                "origin": source.origin,
                "manifests": {
                    k: base64.b64encode(v).decode() for k, v in source.manifests.items()
                },
                "region": region,
                "nat": nat,
                "with_tunnel": with_tunnel,
            }
            (job / "request.json").write_text(json.dumps(request))
            with os.fdopen(
                os.open(
                    log, os.O_CREAT | os.O_WRONLY | os.O_TRUNC | os.O_NOFOLLOW, 0o600
                ),
                "w",
            ) as out:
                subprocess.Popen(
                    [sys.executable, "-u", "-m", "vp.cache_refresh", str(job)],
                    cwd=worker.ROOT,
                    stdin=subprocess.DEVNULL,
                    stdout=out,
                    stderr=subprocess.STDOUT,
                    start_new_session=True,
                    pass_fds=(lock,),
                )
            job = None  # The child owns its private input directory.
            print(
                f"Environment cache refresh scheduled · {expected}\n  Log  {log}",
                file=sys.stderr,
            )
        finally:
            os.close(lock)
    except (OSError, ValueError, subprocess.SubprocessError) as exc:
        print(f"Environment cache refresh could not start · {exc}", file=sys.stderr)
    finally:
        if job is not None:
            shutil.rmtree(job, ignore_errors=True)


def run(job):
    """Build only the exact frozen cache, using the initiating profile and project."""
    try:
        data = json.loads((job / "request.json").read_text())
        settings = data["settings"]
        settings["regions"] = tuple(settings["regions"])
        if settings["profile"]:
            settings["profile"] = Path(settings["profile"])
        cloud = Cloud(config.Settings(**settings))
        source = worker.Source(
            data["name"],
            data["branch"],
            data["revision"],
            data["origin"],
            job / "source.bundle",
            {
                k: base64.b64decode(v, validate=True)
                for k, v in data["manifests"].items()
            },
        )
        slug = project.project_slug(source.manifests)
        with progress.reporting("Refreshing environment cache"):
            project.build(
                cloud,
                slug,
                source.manifests,
                source.revision,
                data["region"],
                with_tunnel=data["with_tunnel"],
                nat=data["nat"],
                source=source,
                expected=data["expected"],
            )
    finally:
        shutil.rmtree(job, ignore_errors=True)


if __name__ == "__main__":
    run(Path(sys.argv[1]))
