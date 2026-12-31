"""Start a private Desktop Commander session on an explicitly selected worker."""

import base64
import http.client
import json
import os
import pwd
import re
import subprocess
import sys
import time
from pathlib import Path

if not __package__:
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from vp import metadata
from vp.scripts import tunnel_tools as tools

ROOT = Path(__file__).resolve().parents[1]
TOOLS = ROOT / "terminal"
RUN = Path("/run/vp-tunnel")
SERVICE = "vp-tunnel.service"


def credentials(resource):
    """Read the two-line payload with the attached identity on each service start."""
    token, _ = metadata.read("instance/service-accounts/default/token")
    auth = {"Authorization": "Bearer " + json.loads(token)["access_token"]}
    client = http.client.HTTPSConnection("secretmanager.googleapis.com", timeout=15)
    try:
        client.request("GET", f"/v1/{resource}:access", headers=auth)
        response = client.getresponse()
        if response.status != 200:
            raise ValueError("Check secret access")
        data = json.load(response)["payload"]["data"]
    finally:
        client.close()
    fields = base64.b64decode(data, validate=True).decode("ascii").splitlines()
    if (
        len(fields) != 2
        or not re.fullmatch(r"tunnel_[A-Za-z0-9_-]+", fields[0])
        or not re.fullmatch(r"[!-~]+", fields[1])
    ):
        raise ValueError("Expected a tunnel ID and runtime key")
    return fields


def serve(resource):
    """Keep the runtime key and client profile in systemd's private runtime directory."""
    os.umask(0o077)
    try:
        identifier, key = credentials(resource)
    except (OSError, http.client.HTTPException, KeyError, TypeError, ValueError):
        raise SystemExit(1) from None
    (RUN / "runtime.key").write_text(key)
    profile = {
        "config_version": 1,
        "control_plane": {
            "base_url": "https://api.openai.com",
            "tunnel_id": identifier,
            "api_key": f"file:{RUN}/runtime.key",
        },
        "health": {"listen_addr": "127.0.0.1:0", "url_file": str(RUN / "health-url")},
        "mcp": {
            "stdio_send_initialized_notification": True,
            "commands": [
                {"channel": "main", "command": " ".join(tools.command(TOOLS))}
            ],
        },
    }
    path = RUN / "client.yaml"
    path.write_text(json.dumps(profile))
    client = str(TOOLS / "tunnel-client")
    os.execv(client, [client, "run", "--profile-file", str(path)])


def ready():
    """Require client readiness and a successful poll from the control plane."""
    address = (RUN / "health-url").read_text().strip()
    match = re.fullmatch(r"http://127[.]0[.]0[.]1:([0-9]{1,5})/?", address)
    if not match or not 1 <= int(match[1]) <= 65535:
        return False
    client = http.client.HTTPConnection("127.0.0.1", int(match[1]), timeout=2)
    try:
        client.request("GET", "/health?details=true")
        response = client.getresponse()
        if response.status != 200:
            return False
        health = json.load(response)
        return (
            health["ready"] is True
            and health["components"]["control-plane"]["status"] == "ok"
        )
    finally:
        client.close()


def unit(user, resource):
    """Run the client and its terminal child as the worker's login user."""
    if not re.fullmatch("[a-z_][a-z0-9_-]*", user) or not re.fullmatch(
        "projects/[a-z0-9-]+/secrets/[A-Za-z0-9_-]+/versions/[A-Za-z0-9_-]+", resource
    ):
        raise ValueError("Invalid tunnel user or secret reference")
    home = f"/home/{user}"
    return f"""[Unit]
Description=vp Desktop Commander tunnel
After=network-online.target
Wants=network-online.target

[Service]
User={user}
WorkingDirectory={home}
Environment=HOME={home}
Environment=PATH={home}/.local/bin:/usr/local/bin:/usr/bin:/bin:/snap/bin
Environment=DESKTOP_COMMANDER_DISABLE_TELEMETRY=1
RuntimeDirectory=vp-tunnel
RuntimeDirectoryMode=0700
UMask=0077
ExecStart=/usr/bin/python3 -IB {home}/tools/vp/vp/tunnel.py serve {resource}
Restart=always
RestartSec=10
KillMode=control-group
StandardOutput=null
StandardError=null

[Install]
WantedBy=multi-user.target
"""


def setup(resource):
    """Claim verified image tools or install them, then wait for the service."""
    user = pwd.getpwuid(os.getuid()).pw_name
    service = unit(user, resource)
    if ROOT != Path(f"/home/{user}/tools/vp"):
        raise ValueError("Expected the worker installation directory")
    path = Path("/etc/systemd/system") / SERVICE
    if path.exists():
        if path.read_text() != service:
            raise ValueError("A different tunnel service is already installed.")
        if healthy():
            return
        subprocess.run(["sudo", "-n", "systemctl", "restart", SERVICE], check=True)
    else:
        install_service(path, service)
    wait_ready()


def install_service(path, service):
    """Reuse verified tools on a retry after a partial installation."""
    if not TOOLS.exists():
        if (
            subprocess.run(
                ["sudo", "-n", "test", "-d", tools.SEED], check=False
            ).returncode
            == 0
        ):
            source = Path(tools.SEED).resolve()
            if source.is_relative_to(Path("/mnt/vp-cache")):
                # Keep the verified private GPU cache on its attached disk;
                # moving it across devices copies the entire Node tree.
                from vp.seed import move_seed

                move_seed(source, TOOLS, privileged=True, bind=True)
            else:
                tools.claim(TOOLS)
        else:
            tools.install(TOOLS)
    tools.check(TOOLS)
    # On a shared-core VM the first Node startup can exhaust the probe
    # timeout while the installation is still competing for disk and CPU.
    command = tools.command(TOOLS)
    try:
        tools.probe(command)
    except subprocess.TimeoutExpired:
        if not (ROOT / ".gateway-id").is_file():
            raise
        tools.probe(command)
    subprocess.run(
        ["sudo", "-n", "tee", str(path)],
        input=service,
        text=True,
        stdout=subprocess.DEVNULL,
        check=True,
    )
    subprocess.run(["sudo", "-n", "systemctl", "daemon-reload"], check=True)
    subprocess.run(
        ["sudo", "-n", "systemctl", "enable", "--now", "--quiet", SERVICE], check=True
    )


def healthy():
    try:
        return ready()
    except (OSError, http.client.HTTPException, KeyError, TypeError, ValueError):
        return False


def wait_ready():
    deadline = time.monotonic() + 100
    while time.monotonic() < deadline:
        if healthy():
            return
        time.sleep(1)
    raise SystemExit(
        "Check the Secret Manager API, worker access, two-line secret and tunnel registration."
    )


if __name__ == "__main__":
    action, reference, *expected = sys.argv[1:]
    if expected and expected != [metadata.read("instance/id")[0]]:
        sys.exit("Worker identity changed")
    {"setup": setup, "serve": serve}[action](reference)
