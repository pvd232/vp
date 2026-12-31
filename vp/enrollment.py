"""Authorize one launcher-selected gateway on a newly installed SSH worker."""

import base64
import fcntl
import json
import os
import re
import socket
import stat
import subprocess
import sys
from pathlib import Path


def _public_key(value):
    """Keep only the OpenSSH algorithm and a single Ed25519 wire-format blob."""
    match = re.fullmatch(
        r"ssh-ed25519[ \t]+([A-Za-z0-9+/]{68})(?:[ \t]+[^\r\n\x00]*)?", value
    )
    if not match or not base64.b64decode(match[1], validate=True).startswith(
        b"\x00\x00\x00\x0bssh-ed25519\x00\x00\x00\x20"
    ):
        raise ValueError("Expected one Ed25519 public key")
    return "ssh-ed25519 " + match[1]


def _check_owner(fd):
    info = os.fstat(fd)
    if info.st_uid != os.getuid() or info.st_mode & 0o022:
        raise ValueError("Unsafe gateway access permissions")
    if not stat.S_ISDIR(info.st_mode) and (
        not stat.S_ISREG(info.st_mode) or info.st_nlink != 1
    ):
        raise ValueError("Expected a regular file without hard links")


def _settings(pairs):
    data = dict(pairs)
    if len(pairs) != 3 or data.keys() != {"project", "account", "public_key"}:
        raise ValueError("Invalid gateway settings")
    return data


def _configured_key(cloud):
    path = Path.home() / ".config/vp/gateway.json"
    if not path.exists():
        return None
    if path.resolve() != path or any(os.path.lexists(p / ".git") for p in path.parents):
        raise ValueError("Keep gateway settings outside checkouts and symlinks")
    with os.fdopen(os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)) as file:
        _check_owner(file.fileno())
        data = json.load(file, object_pairs_hook=_settings)
    if not isinstance(data, dict):
        raise TypeError("Expected a gateway configuration object")
    if (data["project"], data["account"]) != (cloud.project, cloud.account):
        return None
    return _public_key(data["public_key"])


def try_enroll(cloud, host, args):
    """Reuse the installer route without making gateway access a launch requirement."""
    from . import config, lifecycle

    if cloud.account.lower() == cloud.service_account.lower() or lifecycle.local_name():
        return
    try:
        key = _configured_key(cloud)
        if not key:
            return
        if args.project:
            # A checkout's vp.toml must not be able to select the gateway scope.
            local = config.resolve(
                gcp_project=args.gcp_project,
                account_label=getattr(args, "profile_override", None),
            )
            if (local.project, local.account) != (cloud.project, cloud.account):
                return
    except lifecycle.ERRORS:
        print(
            "Gateway access skipped. Check ~/.config/vp/gateway.json.", file=sys.stderr
        )
        return

    vm, ssh, flags = host
    try:
        if vm["project"] != cloud.project or lifecycle.role(vm["name"]) != args.kind:
            raise ValueError("Unexpected gateway target")
        command = '/usr/bin/python3 -I "$HOME/tools/vp/vp/enrollment.py" ' + vm["name"]
        subprocess.run(
            [*ssh, "--command=" + command, *flags],
            input=key.encode("ascii"),
            capture_output=True,
            check=True,
            timeout=30,
        )
    except lifecycle.ERRORS:
        print("Could not confirm gateway access on the worker.", file=sys.stderr)


def _authorize(name, key):
    """Run as the installer login. Serialize appends with VP peer pairing."""
    if socket.gethostname().split(".")[0] != name:
        raise ValueError("Unexpected worker")
    grant = b"restrict " + _public_key(key).encode("ascii") + b" vp-gateway"
    ssh = Path.home() / ".ssh"
    ssh.mkdir(mode=0o700, exist_ok=True)
    directory = os.open(ssh, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        _check_owner(directory)
        flags = os.O_RDWR | os.O_CREAT | os.O_APPEND | os.O_NOFOLLOW | os.O_NONBLOCK
        fd = os.open("authorized_keys", flags, 0o600, dir_fd=directory)
    finally:
        os.close(directory)
    with os.fdopen(fd, "a+b") as out:
        _check_owner(fd)
        fcntl.flock(out, fcntl.LOCK_EX)
        out.seek(0)
        existing = out.read()
        if grant in existing.splitlines():
            return
        if grant.split()[2] in existing.split() or b"vp-gateway" in existing.split():
            raise ValueError("Conflicting gateway key")
        if existing and not existing.endswith(b"\n"):
            out.write(b"\n")
        out.write(grant + b"\n")


if __name__ == "__main__":
    _authorize(sys.argv[1], sys.stdin.read())
