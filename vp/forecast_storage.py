"""Private, bounded local storage for advisory data only."""

import json
import os
import stat
import tempfile
from pathlib import Path

from .runtime_inputs import fingerprint


def _private(path, kind):
    info = path.lstat()
    return kind(info.st_mode) and info.st_uid == os.getuid() and not info.st_mode & 0o077


def discard(path):
    try:
        if _private(path.parent, stat.S_ISDIR):
            path.unlink(missing_ok=True)
    except OSError:
        pass


def read(path, key, field):
    """Slots can collide. Always compare the full request and payload digest."""
    try:
        if _private(path.parent, stat.S_ISDIR) and _private(path, stat.S_ISREG):
            entry = json.loads(path.read_bytes())
            payload = entry[field]
            if isinstance(payload, dict) and entry["digest"] == fingerprint([key, payload]):
                return payload
    except (OSError, ValueError, KeyError, TypeError, RecursionError):
        pass
    return {}


def write(path, key, field, payload):
    root = path.parent
    try:
        root.mkdir(mode=0o700, parents=True, exist_ok=True)
        if not _private(root, stat.S_ISDIR):
            return
        entry = {field: payload, "digest": fingerprint([key, payload])}
        with tempfile.TemporaryDirectory(dir=root) as directory:
            tmp = Path(directory) / field
            tmp.write_text(json.dumps(entry, allow_nan=False))
            tmp.chmod(0o600)
            tmp.replace(path)
    except (OSError, ValueError, TypeError):
        pass
