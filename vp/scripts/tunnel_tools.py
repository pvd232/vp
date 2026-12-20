"""Install the same pinned terminal tools on image builders and fresh workers."""

import hashlib
import json
import os
import shutil
import subprocess
import sys
import tarfile
import tempfile
import urllib.request
import zipfile
from pathlib import Path

NODE = "node-v22.23.4-linux-x64"
CLIENT = "v0.0.23"
LOCK = Path(__file__).with_name("desktop-commander.package-lock.json")
ENTRY = "node_modules/@wonderwhy-er/desktop-commander/dist/index.js"
SEED = "/opt/vp-seed/tunnel"


def verify(path, expected):
    with path.open("rb") as stream:
        if hashlib.file_digest(stream, "sha256").hexdigest() != expected:
            raise ValueError(f"Check the SHA-256 digest for {path.name}")


def download(url, directory, expected):
    target = directory / url.rsplit("/", 1)[1]
    with urllib.request.urlopen(url, timeout=60) as src, target.open("xb") as dst:
        shutil.copyfileobj(src, dst)
    verify(target, expected)
    return target


def install(root):
    """Install verified Linux x86-64 distributions and the locked npm tree."""
    root.mkdir(parents=True)
    with tempfile.TemporaryDirectory() as tmp:
        work = Path(tmp)
        node = download(
            f"https://nodejs.org/dist/v22.23.4/{NODE}.tar.xz",
            work,
            "1805bcd35e6815559bd2eb97db438d3fdb0eb3a5e6a977b7c1badca76337e9ce",
        )
        with tarfile.open(node) as archive:
            archive.extractall(root, filter="data")
        client = download(
            f"https://github.com/openai/tunnel-client/releases/download/{CLIENT}/tunnel-client-{CLIENT}-linux-amd64.zip",
            work,
            "efec9415c4a565f569d93cb535782428bf53d0ec9566afbb80a352e8525c192f",
        )
        with zipfile.ZipFile(client) as archive:
            archive.extract("tunnel-client", root)
        (root / "tunnel-client").chmod(0o700)
        shutil.copyfile(LOCK, root / "package-lock.json")
        package = json.loads(LOCK.read_bytes())["packages"][""]
        (root / "package.json").write_text(json.dumps(package))
        tools = root / NODE / "bin"
        subprocess.run(
            [
                tools / "npm",
                "ci",
                "--ignore-scripts",
                "--omit=dev",
                "--no-fund",
                "--no-audit",
            ],
            cwd=root,
            env={"PATH": f"{tools}:/usr/bin:/bin", "HOME": tmp},
            check=True,
            timeout=480,
        )


def claim(root):
    """Move a private seed into the worker account."""
    subprocess.run(["sudo", "-n", "mv", "-T", SEED, root], check=True)
    subprocess.run(
        ["sudo", "-n", "chown", "-R", f"{os.getuid()}:{os.getgid()}", root], check=True
    )


def probe(command):
    """Confirm that a local MCP handshake returns terminal and file tools."""
    initialize = {
        "protocolVersion": "2025-06-18",
        "capabilities": {},
        "clientInfo": {"name": "vp", "version": "1"},
    }
    requests = [
        {"id": 1, "method": "initialize", "params": initialize},
        {"method": "notifications/initialized", "params": {}},
        {"id": 2, "method": "tools/list", "params": {}},
    ]
    messages = "".join(
        json.dumps({"jsonrpc": "2.0", **item}) + "\n" for item in requests
    )
    with tempfile.TemporaryDirectory() as home:
        output = subprocess.check_output(
            command,
            input=messages,
            text=True,
            stderr=subprocess.DEVNULL,
            cwd=home,
            env={
                "HOME": home,
                "PATH": "/usr/bin:/bin",
                "DESKTOP_COMMANDER_DISABLE_TELEMETRY": "1",
            },
            timeout=30,
        )
    replies = {
        msg.get("id"): msg.get("result") for msg in map(json.loads, output.splitlines())
    }
    if not replies.get(1) or not {"start_process", "read_file", "write_file"} <= {
        tool["name"] for tool in (replies.get(2) or {}).get("tools", [])
    }:
        raise RuntimeError("Desktop Commander failed the local MCP check")


def command(root):
    return [str(root / NODE / "bin/node"), str(root / ENTRY), "--no-onboarding"]


def check(root):
    """Check installed binaries and the Desktop Commander entry point offline."""
    verify(
        root / NODE / "bin/node",
        "94efd062ed066c1a0b332e18249859c905e920eeada5df55d24c99b919629a90",
    )
    verify(
        root / "tunnel-client",
        "6e70d8b256390aa4b7382a5a621eb48450e96606700c43e1afa438539c8dd906",
    )
    if (root / "package-lock.json").read_bytes() != LOCK.read_bytes() or not (
        root / ENTRY
    ).is_file():
        raise ValueError("Check the Desktop Commander installation and package lock")


if __name__ == "__main__":
    action, destination = sys.argv[1:]
    target = Path(destination).resolve()
    {"install": install, "claim": claim}[action](target)
    check(target)
    if action == "claim":
        probe(command(target))
