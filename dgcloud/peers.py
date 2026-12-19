"""Pair two live workers over verified administrator SSH. Exchange public keys only."""

import ipaddress
import json
import os
import re
import shlex
import subprocess
import sys
import tempfile
from concurrent.futures import ThreadPoolExecutor
from contextvars import copy_context
from pathlib import Path

BASE = Path.home() / ".ssh/dgcloud-peers"


def root():
    name = (Path.home() / "tools/dgcloud/launch-project").read_text().strip()
    path = Path.home() / "projects" / name
    if (
        not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]*", name)
        or path.resolve() != path
        or not path.is_dir()
    ):
        raise ValueError("Expected a project checkout")
    return path


def address(vm):
    ip = ipaddress.IPv4Address(vm["networkInterfaces"][0]["networkIP"])
    if not ip.is_private or not str(vm["id"]).isdecimal():
        raise ValueError("Invalid private worker")
    return str(ip)


def identity(vm):
    return BASE / str(vm["id"])


def transport(local, peer, *, shell=False):
    host = "compute." + str(peer["id"])
    known = identity(local) / host
    key = identity(local) / ("shell" if shell else "key")
    if not known.is_file() or (shell and not key.is_file()):
        return None
    return [
        "ssh",
        "-F",
        "/dev/null",
        "-a",
        "-i",
        str(key),
        "-o",
        "IdentitiesOnly=yes",
        "-o",
        "BatchMode=yes",
        "-o",
        "ConnectTimeout=10",
        "-o",
        "StrictHostKeyChecking=yes",
        "-o",
        "HostKeyAlias=" + host,
        "-o",
        "UserKnownHostsFile=" + str(known),
    ], address(peer)


def public(path):
    kind, key, *_ = path.read_text().split()
    if kind != "ssh-ed25519" or not re.fullmatch("[A-Za-z0-9+/=]+", key):
        raise ValueError("Invalid peer key")
    return kind + " " + key


def remember(owner, repo):
    if not re.fullmatch("[0-9a-f]{32}", owner) or not re.fullmatch(
        "[0-9a-f]{64}", repo
    ):
        raise ValueError("Invalid pairing scope")
    pref = Path.home() / ".config/dgcloud/accounts/peer-shell" / owner / repo
    pref.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    pref.touch(mode=0o600)


def configure(vm, peer=None, owner=None):
    import fcntl
    import socket
    import urllib.request

    req = urllib.request.Request(
        "http://metadata.google.internal/computeMetadata/v1/instance/id",
        headers={"Metadata-Flavor": "Google"},
    )
    with urllib.request.build_opener(urllib.request.ProxyHandler({})).open(
        req, timeout=4
    ) as response:
        if (
            response.read().decode().strip() != str(vm["id"])
            or socket.gethostname().split(".")[0] != vm["name"]
        ):
            raise ValueError("Worker changed during pairing")
    checkout = root()
    if not Path("/usr/bin/rrsync").is_file():
        raise ValueError("Missing rrsync")
    origin = subprocess.check_output(
        ["git", "-C", str(checkout), "config", "--get", "remote.origin.url"], text=True
    ).strip()
    if not origin or not re.fullmatch(
        r"/home/[a-zA-Z0-9_.-]+/projects/[a-zA-Z0-9_.-]+", str(checkout)
    ):
        raise ValueError("Invalid checkout")
    folder = identity(vm)
    folder.mkdir(mode=0o700, parents=True, exist_ok=True)
    key = folder / "key"
    with (folder / "lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        for private in (key, folder / "shell"):
            if not private.exists():
                subprocess.run(
                    ["ssh-keygen", "-q", "-t", "ed25519", "-N", "", "-f", str(private)],
                    check=True,
                )
        import hashlib

        repo = hashlib.sha256((str(checkout) + "\0" + origin).encode()).hexdigest()
        if peer is None:
            return {
                "repo": repo,
                "public": public(folder / "key.pub"),
                "shell": public(folder / "shell.pub"),
                "host": public(Path("/etc/ssh/ssh_host_ed25519_key.pub")),
            }
        if peer["repo"] != repo:
            raise ValueError("Peer checkout differs")
        if owner:
            remember(owner, repo)
        if "id" not in peer:
            return
        host = "compute." + peer["id"]
        auth = BASE.parent / "authorized_keys"
        if auth.is_symlink():
            raise ValueError("Unexpected SSH configuration")
        tag = " dgcloud-peer-" + peer["id"]
        line = f'from="{peer["ip"]}",restrict,command="/usr/bin/rrsync -munge -no-del -no-lock {checkout}" {peer["public"]}{tag}'
        grants = [line]
        if peer.get("shell"):
            grants.append(
                f'from="{peer["ip"]}",restrict,pty {peer["shell"]} dgcloud-shell-{peer["id"]}'
            )
        with os.fdopen(
            os.open(auth, os.O_RDWR | os.O_CREAT | os.O_APPEND | os.O_NOFOLLOW, 0o600),
            "a+",
        ) as out:
            fcntl.flock(out, fcntl.LOCK_EX)
            out.seek(0)
            lines = out.read().splitlines()
            for grant in grants:
                if grant not in lines:
                    out.write("\n" + grant + "\n")
        (folder / host).write_text(host + " " + peer["host"] + "\n")
        if owner and peer.get("shell"):
            (folder / (host + ".shell")).touch(mode=0o600)


def login(cloud, short, name):
    from . import lifecycle, metadata

    rows = lifecycle.inventory(cloud)
    local = lifecycle.local_name()
    here = lifecycle.select(cloud, lifecycle.role(local), local, rows=rows)
    peer = lifecycle.select(cloud, short, name, rows=rows)
    if not peer or peer["status"] != "RUNNING" or peer["id"] == here["id"]:
        raise ValueError(f"Expected another running {short} worker in {cloud.project}")
    if (
        metadata.read("instance/id")[0] != str(here["id"])
        or metadata.read("project/project-id")[0] != cloud.project
    ):
        raise ValueError("Worker identity changed")
    route = transport(here, peer, shell=True)
    hint = f"On your launch computer run vp ssh {short} --pair for {cloud.project}."
    if not route:
        raise RuntimeError(hint)
    ssh, ip = route
    from . import progress

    with progress.pause():
        result = subprocess.call([*ssh, ip])
    if result == 255:
        raise RuntimeError(f"Private SSH failed. {hint}")
    return result


def pair(cloud, name, *, enable_shell=False, peer_name=None):
    from . import accounts, lifecycle, ssh_config, transfer
    from .ownership import owner_id

    rows = [v for v in lifecycle.inventory(cloud) if v["status"] == "RUNNING"]
    targets = [v for v in rows if v["name"] == name]
    others = [v for v in rows if ssh_config.role(v["name"]) != ssh_config.role(name)]
    if peer_name is not None:
        others = [v for v in others if v["name"] == peer_name]
        if len(others) != 1:
            raise ValueError("Choose a running opposite-role peer by full VM name")
    local = lifecycle.local_name()
    if local:
        # Bind a nested launch to its actual parent even if another CPU is running.
        others = [v for v in others if v["name"] == local]
    if len(targets) != 1 or (enable_shell and len(others) != 1):
        if enable_shell:
            raise ValueError("Expected one running peer")
        return
    owner = owner_id(cloud)
    scope = accounts.root() / "peer-shell" / owner
    machines = targets + (others if len(others) == 1 else [])
    if len(machines) == 1 and not scope.is_dir():
        return
    shell = False

    def invoke(vm, peer=None):
        args = json.dumps(
            [{"name": vm["name"], "id": str(vm["id"])}, peer, owner if shell else None]
        )
        if vm["name"] == local:
            return configure(*json.loads(args))
        # A fresh child has an IAP host key from installation. Re-pair an
        # existing child over its pinned shell if it was launched elsewhere.
        with tempfile.TemporaryDirectory() as tmp:
            direct = (
                transport(others[0], vm, shell=True)
                if local
                and len(others) == 1
                and (
                    identity(others[0]) / ("compute." + str(vm["id"]) + ".shell")
                ).is_file()
                else None
            )
            if direct:
                ssh, host = direct
            else:
                host, route = transfer.route_for(cloud, vm)
                config = Path(tmp) / "config"
                config.write_text(route)
                ssh = [
                    "ssh",
                    "-a",
                    "-F",
                    str(config),
                    "-o",
                    "BatchMode=yes",
                    "-o",
                    "ConnectTimeout=8",
                ]
            result = subprocess.run(
                [*ssh, host, "/usr/bin/python3 -I - " + shlex.quote(args)],
                input=Path(__file__).read_text(),
                text=True,
                capture_output=True,
                check=True,
                timeout=25,
            )
            return json.loads(result.stdout)

    with ThreadPoolExecutor(max_workers=2) as pool:
        queries = [pool.submit(copy_context().run, invoke, vm) for vm in machines]
        keys = [query.result() for query in queries]
        repo = keys[0]["repo"]
        if not re.fullmatch("[0-9a-f]{64}", repo):
            raise ValueError("Invalid repository identity")
        pref = scope / repo
        shell = enable_shell or pref.is_file()
        if len(keys) == 1 or repo != keys[1]["repo"]:
            if enable_shell:
                raise ValueError("Worker checkouts differ")
            if shell:
                invoke(targets[0], {"repo": repo})
            return
        for vm, key in zip(machines, keys):
            key.update(ip=address(vm), id=str(vm["id"]))
            for field in ("public", "host", "shell"):
                if not re.fullmatch(r"ssh-ed25519 [A-Za-z0-9+/=]+", key[field]):
                    raise ValueError("Invalid public key")
            if not shell:
                key.pop("shell")
        for future in [
            pool.submit(copy_context().run, invoke, vm, key)
            for vm, key in zip(machines, keys[::-1])
        ]:
            future.result()
        if enable_shell:
            remember(owner, repo)
    if shell:
        print("Paired CPU and GPU for SSH and transfers", file=sys.stderr)
        return
    print("Paired CPU and GPU for direct transfers", file=sys.stderr)


def try_pair(cloud, name):
    from . import lifecycle

    try:
        pair(cloud, name)
    except lifecycle.ERRORS as error:
        print(
            f"Worker pairing failed. Retry with vp ssh {name.split('-')[1]}. {error}",
            file=sys.stderr,
        )


if __name__ == "__main__":
    print(json.dumps(configure(*json.loads(sys.argv[1]))))
