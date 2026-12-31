"""Project-relative rsync over a private snapshot of the verified IAP route."""

import ipaddress
import os
import pwd
import re
import shlex
import shutil
import subprocess
import sys
import tempfile
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from pathlib import Path

from . import accounts, lifecycle, metadata, peers, progress, ssh_config

EXCLUDE = (
    ".git",
    ".ssh",
    ".gnupg",
    ".aws",
    ".config",
    # A recursive upload must never replace a worker's installed runtime links.
    ".venv",
    ".lake",
    ".elan",
    ".vp",
    "__pycache__",
    ".viper-fetch.*",
    ".env*",
    ".netrc",
    ".git-credentials",
    "id_rsa*",
    "id_ed25519*",
    "id_ecdsa*",
    "google_compute_engine*",
    ".npmrc",
    ".pypirc",
    ".kube",
    "vp-save*",
    "*.pem",
    "*.key",
    "*credentials*.json",
)
REMOTE = re.compile(r"^(cpu|gpu|vp-(?:cpu|gpu)-[0-9]+-[0-9]+):(.*)$")


def endpoint(source, destination):
    left, right = REMOTE.fullmatch(source), REMOTE.fullmatch(destination)
    if bool(left) == bool(right):
        raise ValueError("Use one worker endpoint, e.g. vp scp ./data gpu:")
    target, path = (left or right).groups()
    local = destination if left else source
    if REMOTE.match(local) or re.match(r"^[^/]+:", local):
        raise ValueError("Use a local path and one worker endpoint")
    validate_path(path)
    return target, path or ".", Path(local).expanduser().absolute(), bool(right)


def validate_path(path):
    if path.startswith("/") or any(
        not re.fullmatch(r"[A-Za-z0-9_.][A-Za-z0-9_.+-]*", part)
        or part == ".."
        or blocked(part)
        for part in Path(path).parts
    ):
        raise ValueError(
            "Use a project-relative worker path without credentials or '..'"
        )


def blocked(name):
    return any(Path(name.lower()).match(pattern) for pattern in EXCLUDE)


def check(local, upload):
    if not shutil.which("rsync"):
        raise RuntimeError("Install rsync on the launching computer")
    if (
        any(blocked(part) for part in (*local.parts, *local.resolve().parts))
        or local.is_symlink()
    ):
        raise ValueError("Refusing a credential, private directory or symlink")
    if upload and local.resolve() in (Path.home(), Path("/")):
        raise ValueError("Select a project file or directory")
    if upload and not (local.is_file() or local.is_dir()):
        raise ValueError(f"Missing file or directory: {local}")


def checkout(vm, path):
    # Never use a remote shell's current directory or follow a project symlink.
    command = [
        "set -eu",
        "umask 077",
        'test "$(hostname -s)" = ' + shlex.quote(vm["name"]),
        'infra="$HOME/tools/vp"',
        'project=$(cat "$infra/launch-project")',
        'case "$project" in ""|.*|*[!a-zA-Z0-9_.-]*) echo "Expected a project worker" >&2; exit 1;; esac',
        'root="$HOME/projects/$project"',
        'cd "$root"',
        'test "$(pwd -P)" = "$root"',
    ]
    for parent in reversed([Path(path), *Path(path).parents]):
        command.append("test ! -L " + shlex.quote(str(parent)))
    return command


def server(vm, path, upload):
    command = checkout(vm, path)
    if upload:
        # Keep partial files out of Git and out of the Spot recovery archive.
        command.extend(
            [
                'mkdir -p "$infra/transfers"',
                'exec rsync --temp-dir="$infra/transfers" --partial-dir="$infra/transfers"',
            ]
        )
    else:
        command.append("exec rsync")
    return "; ".join(command)


def route_for(cloud, vm, shell=False):
    short = ssh_config.role(vm["name"])
    route = ssh_config.alias(
        vm["name"],
        str(vm["id"]),
        short=short,
        project=cloud.project,
        account=cloud.account,
        zone=vm["zone"],
        forward_agent=shell and lifecycle.forward_agent(cloud, vm),
    )
    return accounts.ssh_name(short), route


def options():
    return [
        "rsync",
        "-rt",
        "--progress",
        *("--exclude=" + item for item in (*EXCLUDE, ".vp-partial")),
    ]


def copy(cloud, vm, local, path, upload, *, shell=False):
    host, route = route_for(cloud, vm, shell)
    with tempfile.TemporaryDirectory() as tmp, progress.pause():
        config = Path(tmp) / "config"
        config.write_text(route)
        ssh = ["ssh", "-F", str(config), "-o", "BatchMode=yes"]
        remote = host + ":" + path
        ends = [str(local), remote] if upload else [remote, str(local)]
        print(
            f"{cloud.account} · {cloud.project} · {vm['name']}\n{ends[0]} → {ends[1]}",
            file=sys.stderr,
            flush=True,
        )
        # macOS openrsync parses --rsync-path itself and aborts on shell syntax.
        # Hand the fixed remote preamble directly to OpenSSH instead.
        wrapper = Path(tmp) / "transport"
        wrapper.write_text(
            '#!/bin/sh\nset -eu\ntest "$1" = '
            + shlex.quote(host)
            + ' && test "$2" = rsync || exit 2\nshift 2\nexec '
            + shlex.join([*ssh, "-a", host, server(vm, path, upload)])
            + ' "$@"\n'
        )
        wrapper.chmod(0o700)
        cmd = [
            *options(),
            "-e",
            shlex.quote(str(wrapper)),
        ]
        if not upload:
            cmd += ["--partial-dir=.vp-partial"]
        if subprocess.run(
            [*cmd, "--", *ends], stdout=sys.stderr, check=False
        ).returncode:
            raise RuntimeError(
                f"Transfer failed. Retry with vp scp using {vm['name']}:"
            )
        print("Transfer complete", file=sys.stderr)
        if shell and sys.stdin.isatty() and sys.stdout.isatty():
            return subprocess.call([*ssh, host])


def running(cloud, target, rows=None):
    short = target if target in lifecycle.WORKLOAD else ssh_config.role(target)
    vm = lifecycle.select(cloud, short, None if target == short else target, rows=rows)
    if not vm or vm["status"] != "RUNNING":
        raise ValueError(f"No running {target} in {cloud.project} for {cloud.account}")
    return vm


@contextmanager
def transfer_agent(tmp, src, dst, user, known):
    """Forward one short-lived signing capability restricted to this SSH hop."""
    sock = str(tmp / "agent")
    env = {**os.environ, "SSH_AUTH_SOCK": sock}
    with subprocess.Popen(
        ["ssh-agent", "-D", "-a", sock],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    ) as agent:
        try:
            for _ in range(100):
                if Path(sock).is_socket():
                    break
                time.sleep(0.02)
            subprocess.run(
                [
                    "ssh-add",
                    "-q",
                    "-t",
                    "120",
                    "-H",
                    str(known),
                    "-h",
                    src,
                    "-h",
                    f"{src}>{user}@{dst}",
                    str(Path.home() / ".ssh/google_compute_engine"),
                ],
                check=True,
                env=env,
                stdin=subprocess.DEVNULL,
                timeout=12,
            )
            yield env
        finally:
            agent.terminate()


def worker_copy(cloud, here, peer, local, path, upload):
    if (
        metadata.read("instance/id")[0] != str(here["id"])
        or metadata.read("project/project-id")[0] != cloud.project
    ):
        raise ValueError("Worker identity changed")
    check(local, upload)
    route = peers.transport(here, peer)
    if not route:
        raise RuntimeError(
            f"Workers are unpaired. On your computer run vp ssh {ssh_config.role(peer['name'])} --gcp {cloud.project} to pair them."
        )
    ssh, host = route
    remote = host + ":" + path
    ends = [str(local), remote] if upload else [remote, str(local)]
    with progress.pause():
        subprocess.run(
            [*options(), "-e", shlex.join(ssh), "--", *ends],
            check=True,
            stdout=sys.stderr,
        )
    print("Transfer complete", file=sys.stderr)


def direct(cloud, left, right, plan, *, expected=None):
    """Control both endpoints over IAP. The data socket stays inside the VPC."""
    validate_path(left[2])
    validate_path(right[2])
    rows = lifecycle.inventory(cloud)
    source, dest = (running(cloud, match[1], rows) for match in (left, right))
    if expected and (source["id"], dest["id"]) != expected:
        raise ValueError("Transfer worker changed during launch")
    if source["id"] == dest["id"]:
        raise ValueError("Choose two different workers")
    print(
        f"{cloud.account} · {cloud.project} · {source['name']}:{left[2]} → {dest['name']}:{right[2]}",
        flush=True,
        file=sys.stderr,
    )
    if plan:
        return
    name = lifecycle.local_name()
    if name in (source["name"], dest["name"]):
        upload = name == source["name"]
        here, peer, near, far = (
            (source, dest, left, right) if upload else (dest, source, right, left)
        )
        local = peers.root() / near[2]
        if local.resolve() != local:
            raise ValueError("Unexpected project symlink")
        return worker_copy(cloud, here, peer, local, far[2] or ".", upload)
    address = str(ipaddress.IPv4Address(dest["networkInterfaces"][0]["networkIP"]))
    if not ipaddress.ip_address(address).is_private:
        raise ValueError("Expected a private destination address")
    with ThreadPoolExecutor(max_workers=2) as pool:
        list(pool.map(lambda vm: lifecycle.connection(cloud, vm), (source, dest)))
    host, route = route_for(cloud, source)
    route_for(cloud, dest)
    src, dst = ("compute." + str(vm["id"]) for vm in (source, dest))
    user = pwd.getpwuid(os.getuid()).pw_name
    known = Path.home() / ".ssh/google_compute_known_hosts"
    keys = [
        line
        for line in known.read_text().splitlines()
        if line.startswith(dst + " ssh-ed25519 ")
    ]
    if len(keys) != 1:
        raise ValueError("Expected one verified destination host key")
    with tempfile.TemporaryDirectory() as directory, progress.pause():
        tmp = Path(directory)
        config = tmp / "config"
        config.write_text(route)
        command = checkout(source, left[2])
        command += [
            "tmp=$(mktemp -d)",
            'trap \'rm -f "$tmp/hosts"; rmdir "$tmp"\' EXIT',
            "echo " + shlex.quote(keys[0]) + ' > "$tmp/hosts"',
        ]
        hop = [
            "ssh",
            "-F",
            "/dev/null",
            "-a",
            "-o",
            "BatchMode=yes",
            "-o",
            "ConnectTimeout=12",
            "-o",
            "StrictHostKeyChecking=yes",
            "-o",
            "HostKeyAlias=" + dst,
        ]
        cmd = [*options(), "--rsync-path=" + server(dest, right[2], True)]
        command.append(
            shlex.join(cmd)
            + ' -e "'
            + shlex.join(hop)
            + ' -o UserKnownHostsFile=$tmp/hosts" -- '
            + shlex.join([left[2] or "./", f"{user}@{address}:" + (right[2] or ".")])
        )
        with transfer_agent(tmp, src, dst, user, known) as env:
            return subprocess.call(
                [
                    "ssh",
                    "-F",
                    str(config),
                    "-A",
                    "-o",
                    "BatchMode=yes",
                    host,
                    "; ".join(command),
                ],
                env=env,
                stdout=sys.stderr,
            )


def existing(cloud, source, destination, plan):
    left, right = REMOTE.fullmatch(source), REMOTE.fullmatch(destination)
    if left and right:
        return direct(cloud, left, right, plan)
    target, path, local, upload = endpoint(source, destination)
    check(local, upload)
    name = lifecycle.local_name()
    rows = lifecycle.inventory(cloud) if name else None
    vm = running(cloud, target, rows)
    if plan:
        print(
            f"{cloud.account} · {cloud.project} · {vm['name']}\n{source} → {destination}"
        )
        return
    if name:
        here = running(cloud, name, rows)
        if here["id"] == vm["id"]:
            raise ValueError("Both paths are on this VM. Use cp.")
        return worker_copy(cloud, here, vm, local, path, upload)
    lifecycle.connection(cloud, vm)
    return copy(cloud, vm, local, path, upload)


def launch_source(cloud, value):
    """Pin the source before allocating a VM."""
    match = REMOTE.fullmatch(value)
    if match:
        validate_path(match[2])
        return running(cloud, match[1])
    check(Path(value).expanduser().absolute(), True)
    return None


def deliver(cloud, lease, upload, source, *, shell):
    if source is None:
        return copy(
            cloud, lease, Path(upload).expanduser().absolute(), ".", True, shell=shell
        )
    left = REMOTE.fullmatch(source["name"] + ":" + REMOTE.fullmatch(upload)[2])
    right = REMOTE.fullmatch(lease["name"] + ":")
    result = direct(cloud, left, right, False, expected=(source["id"], lease["id"]))
    if result or not (shell and sys.stdin.isatty() and sys.stdout.isatty()):
        return result
    host, route = route_for(cloud, lease, shell=True)
    with tempfile.TemporaryDirectory() as tmp, progress.pause():
        config = Path(tmp) / "config"
        config.write_text(route)
        return subprocess.call(["ssh", "-F", str(config), host])
