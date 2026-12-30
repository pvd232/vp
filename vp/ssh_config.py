"""Verify and atomically maintain project-scoped CPU and GPU SSH aliases."""

import fcntl
import hashlib
import os
import pwd
import re
import shlex
import shutil
import socket
import subprocess
import sys
import tempfile
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from . import accounts, latency, telemetry

PREFIX = {kind: "vp-" + kind for kind in ("cpu", "gpu")}


def role(name):
    """Identify a vp worker by its complete generated name."""
    for short in PREFIX:
        if re.fullmatch(rf"vp-{short}-[0-9]+-[0-9]+", name):
            return short
    raise ValueError("Use cpu, gpu or VM_NAME from vp status.")


def markers(short):
    """Return the exact delimiters for a managed alias."""
    if short not in PREFIX:
        raise ValueError("Use cpu or gpu.")
    short = accounts.ssh_name(short)
    return f"# BEGIN vp {short}\n", f"# END vp {short}\n"


def _identity(project, account):
    # OpenSSH expands percent tokens inside ProxyCommand before running the shell.
    return f"--project={project}", "--account=" + account.replace("%", "%%")


def _shared(short, project, account):
    key = hashlib.sha256(f"{project}\0{account.lower()}".encode()).hexdigest()[:12]
    return f"{short}-{project}-{key}"


def _rename(block, short, host):
    return block.replace(
        f"# BEGIN vp {short}\nHost {short}\n",
        f"# BEGIN vp {host}\nHost {host}\n",
    ).replace(f"# END vp {short}\n", f"# END vp {host}\n")


def _managed_routes(text, short):
    """Identify verified managed routes by the worker and its project/account."""
    pattern = re.compile(
        rf"^# BEGIN vp ({short}(?:-[a-z0-9_-]+)?)\n"
        rf"Host \1(?: {short})?\n((?:    [^\n]+\n)+)# END vp \1\n",
        re.MULTILINE,
    )
    for match in pattern.finditer(text):
        body = match[2]
        proxy = re.search(
            rf"^    ProxyCommand .+ compute start-iap-tunnel (vp-{short}-[0-9]+-[0-9]+) %p --project=([a-z0-9-]+) --account=([a-zA-Z0-9@_.%+-]+) ",
            body,
            re.MULTILINE,
        )
        if not proxy or body.count("ProxyCommand ") != 1:
            raise ValueError(f"Check the {short} proxy in ~/.ssh/config.")
        identity = (proxy[2], proxy[3].replace("%%", "%"))
        host = match[1]
        if host == short:
            host = _shared(short, *identity)
        yield match, host, proxy[1], identity


def _routes(text, short, active, identity=None, *, previous=None):
    """Keep the verified long aliases and give only the active one the short name."""
    routes = list(_managed_routes(text, short))
    seen = set()
    if active and not any(host == active and (identity is None or scope == identity)
                          for _, host, _, scope in routes):
        active = next((host for _, host, _, scope in routes
                       if host.startswith(active + "-") and scope == identity), None)
    pieces = []
    pos = 0
    for match, host, _, scope in routes:
        if previous is not None and (
            match[1] == short or match[0].splitlines()[1].endswith(" " + short)
        ):
            previous.append(host)
        if host in seen:
            raise ValueError(f"Duplicate SSH alias {host}")
        seen.add(host)
        extra = " " + short if host == active and (identity is None or scope == identity) else ""
        pieces.extend((
            text[pos:match.start()],
            f"# BEGIN vp {host}\nHost {host}{extra}\n{match[2]}# END vp {host}\n",
        ))
        pos = match.end()
    return "".join([*pieces, text[pos:]])


def _worker_route(text, block, short, base, *, vm, project, account,
                  released=None, live=None):
    """Keep each live worker's own slot and remove only routes in this identity."""
    scope = (project, account)
    routes = list(_managed_routes(text, short))
    for _, host, name, identity in routes:
        if identity != scope:
            continue
        if (live is not None and name not in live) or (
            not vm and (released is None or name == released)
        ):
            text = update(text, "", short, project=project, account=account,
                          released=name, host=host)
    if not vm:
        return text, base
    routes = list(_managed_routes(text, short))
    existing = None
    for _, host, name, identity in routes:
        if name != vm or identity != scope:
            continue
        if existing is None and (host == base or host.startswith(base + "-")):
            existing = host
        else:
            # Reconcile a verified exact worker to a single canonical alias.
            text = update(text, "", short, project=project, account=account,
                          released=name, host=host)
    occupied = {host for _, host, _, _ in _managed_routes(text, short)}
    host = existing or base
    if not existing:
        slot = 2
        while host in occupied:
            host = f"{base}-{slot}"
            slot += 1
    block = _rename(block, base, host)
    return update(text, block, short, project=project, account=account, host=host), host


def select_routes(state):
    """Repoint existing shortcuts after switching accounts without contacting a VM."""
    path = Path.home() / ".ssh/config"
    if not path.exists():
        return
    directory = os.open(path.parent, os.O_RDONLY)
    try:
        fcntl.flock(directory, fcntl.LOCK_EX)
        if path.is_symlink():
            raise ValueError("Refusing to replace a symlink at ~/.ssh/config.")
        original = path.read_text()
        result = original
        label = state["active"]
        for short in PREFIX:
            active = (
                f"{short}-{label}-{state['accounts'][label]['project']}"
                if label
                else None
            )
            row = state["accounts"][label] if label else None
            identity = (row["project"], row["email"]) if row else None
            result = _routes(result, short, active, identity)
        if result != original:
            with tempfile.TemporaryDirectory(dir=path.parent) as tmp:
                candidate = Path(tmp) / "config"
                candidate.write_text(result)
                candidate.chmod(0o600)
                if path.read_text() != original:
                    raise RuntimeError("SSH configuration changed. Retry.")
                os.replace(candidate, path)
    finally:
        os.close(directory)


def update(config, block, short, *, project, account, released=None, host=None):
    """Edit just this client’s managed alias, preserving newer leases and user entries."""
    host = host or accounts.ssh_name(short)
    begin, end = f"# BEGIN vp {host}\n", f"# END vp {host}\n"
    if begin in config or end in config:
        before, _, rest = config.partition(begin)
        old, found, after = rest.partition(end)
        if (
            not found
            or begin in after
            or end in before + after
            or not re.fullmatch(rf"Host {host}\n(?:    [^\n]+\n)+", old)
        ):
            raise ValueError(f"Check the {short} markers in ~/.ssh/config.")
        proxy = re.search(
            rf"^    ProxyCommand .+ compute start-iap-tunnel (vp-{short}-[0-9]+-[0-9]+) %p (.+)$",
            old,
            re.MULTILINE,
        )
        if not proxy:
            raise ValueError(f"Check the {short} proxy in ~/.ssh/config.")
        if not proxy[2].startswith(" ".join(_identity(project, account)) + " "):
            if block:
                raise ValueError(
                    f"The {short} alias belongs to a different project or account."
                )
            return config
        if released and released != proxy[1]:
            return config
        config = before + after
    elif not block:
        return config
    for hosts in re.findall(r"(?im)^[ \t]*host[ \t=]+([^\n]+)", config):
        if host in shlex.split(hosts.lower(), comments=True):
            raise ValueError(f"Found an unmanaged {short} alias. Check ~/.ssh/config.")
    # Keep global options global and put the specific alias before wildcard hosts.
    first = re.search(r"(?im)^(?:[ \t]*#[^\n]*\n)*[ \t]*(?:host|match)[ \t=]", config)
    pos = first.start() if first else len(config)
    prefix = config[:pos]
    if block and prefix and not prefix.endswith("\n"):
        prefix += "\n"
    return prefix + block + config[pos:]


def alias(vm, instance_id, *, short, project, account, zone, forward_agent=False):
    """Build an IAP alias only after gcloud has verified the worker host key."""
    if role(vm) != short or not re.fullmatch(r"[0-9]+", instance_id or ""):
        raise ValueError(f"Unexpected {short} VM name or GCP instance ID.")
    if (
        not re.fullmatch(r"[a-z0-9-]+", project or "")
        or not re.fullmatch(r"[a-zA-Z0-9@_.%+-]+", account or "")
        or not re.fullmatch(r"[a-z0-9-]+", zone or "")
    ):
        raise ValueError("Invalid project, account or zone for SSH.")
    host = f"compute.{instance_id}"
    keys = Path.home() / ".ssh/google_compute_known_hosts"
    if subprocess.run(
        ["ssh-keygen", "-F", host, "-f", keys], check=False, stdout=subprocess.DEVNULL
    ).returncode:
        raise RuntimeError(
            f"Missing verified host key for {vm}. Connect with gcloud compute ssh first."
        )
    gcloud = shutil.which("gcloud")
    if not gcloud:
        raise RuntimeError("Google Cloud CLI is missing from PATH.")
    proxy = shlex.join(
        [
            gcloud,
            "compute",
            "start-iap-tunnel",
            vm,
            "%p",
            *_identity(project, account),
            f"--zone={zone}",
            "--listen-on-stdin",
            "--verbosity=error",
        ]
    )
    # ssh runs after the vp process exits. Keep the same SDK login.
    proxy = accounts.sdk_prefix().replace("%", "%%") + proxy
    user = pwd.getpwuid(os.getuid()).pw_name
    begin, end = markers(short)
    return f"""{begin}Host {accounts.ssh_name(short)}
    HostName {host}
    HostKeyAlias {host}
    User {user}
    StrictHostKeyChecking yes
    ForwardAgent {"yes" if forward_agent is True else "no"}
    IdentityFile ~/.ssh/google_compute_engine
    IdentitiesOnly yes
    UserKnownHostsFile ~/.ssh/google_compute_known_hosts
    CheckHostIP no
    ProxyCommand {proxy}
{end}"""


def _exchange(channel, vm):
    """Verify the host before timing echoes. Exclude SSH login and the first echo."""
    samples = []
    host = ""
    try:
        channel.settimeout(30)
        with channel.makefile("rb") as stream:
            host = stream.readline(160).strip().decode(errors="replace")
            if host == vm:
                channel.settimeout(2)
                for i in range(6):
                    line = f"{i}\n".encode()
                    start = time.perf_counter_ns()
                    channel.sendall(line)
                    if stream.readline(16) != line:
                        break
                    if i:
                        samples.append((time.perf_counter_ns() - start) / 1e6)
    except OSError:
        pass
    finally:
        channel.close()
    return host, samples


def _measure(command, vm, short, zone):
    """Time sequential remote echoes only after verifying the worker."""
    remote = r"""hostname -s && while IFS= read -r x; do printf '%s\n' "$x"; done"""
    client, child = socket.socketpair()
    with client, ThreadPoolExecutor(max_workers=1) as pool:
        reply = pool.submit(_exchange, client, vm)
        with child:
            check = subprocess.run(
                [*command, remote],
                check=False,
                stdin=child,
                stdout=child,
                stderr=subprocess.PIPE,
                timeout=30,
                text=True,
            )
        if check.returncode:
            raise RuntimeError(check.stderr.strip() or f"SSH failed for {short}")
        host, samples = reply.result()
    if host != vm:
        raise RuntimeError(f"SSH returned the wrong host for {short}.")
    if len(samples) >= 3:
        latency.record(zone.rsplit("-", 1)[0], samples)
        telemetry.publish(zone.rsplit("-", 1)[0], samples)


def schedule_rtt(cloud, lease):
    """Let sampling outlive checkout, independent of local alias installation."""
    try:
        subprocess.Popen(
            [
                sys.executable, "-m", "vp.ssh_config",
                lease["name"], str(lease["id"]), lease["zone"],
                cloud.project, cloud.account,
            ],
            cwd=Path(__file__).resolve().parents[1],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            start_new_session=True,
        )
    except (OSError, ValueError, subprocess.SubprocessError):
        pass


def _command(config, host):
    return [
        "ssh", "-F", config, "-S", "none", "-a", "-T",
        "-o", "BatchMode=yes", "-o", "ConnectTimeout=20", host,
    ]


def _capture(vm, instance_id, zone, project, account):
    # Pin the instance key and IAP route even if another launch moves the alias.
    short = role(vm)
    block = alias(
        vm, instance_id, short=short, project=project, account=account, zone=zone
    )
    with tempfile.TemporaryDirectory() as directory:
        config = Path(directory) / "config"
        config.write_text(block)
        _measure(_command(config, accounts.ssh_name(short)), vm, short, zone)


def _verify(command, vm, short):
    check = subprocess.run(
        [*command, "hostname -s"],
        stdin=subprocess.DEVNULL,
        capture_output=True,
        timeout=30,
        text=True,
        check=False,
    )
    if check.returncode:
        raise RuntimeError(check.stderr.strip() or f"SSH failed for {short}")
    if check.stdout.strip() != vm:
        raise RuntimeError(f"SSH returned the wrong host for {short}.")


def sync(
    short,
    vm=None,
    instance_id=None,
    *,
    project,
    account,
    zone=None,
    released=None,
    forward_agent=False,
    live=None,
):
    """Verify and install a distinct worker route; live() supplies fresh scoped names."""
    block = (
        alias(
            vm,
            instance_id,
            short=short,
            project=project,
            account=account,
            zone=zone,
            forward_agent=forward_agent,
        )
        if vm
        else ""
    )
    path = Path.home() / ".ssh/config"
    if not block and not path.exists():
        return
    path.parent.mkdir(mode=0o700, exist_ok=True)
    # Lock the directory rather than the config inode replaced at commit.
    directory = os.open(path.parent, os.O_RDONLY)
    try:
        fcntl.flock(directory, fcntl.LOCK_EX)
        if path.is_symlink():
            raise ValueError("Refusing to replace a symlink at ~/.ssh/config.")
        original = path.read_bytes() if path.exists() else b""
        host = accounts.ssh_name(short)
        if host == short:
            host = _shared(short, project, account)
            block = _rename(block, short, host)
        previous = []
        normalized = _routes(original.decode(), short, None, previous=previous)
        if re.search(
            rf"(?im)^\s*host[ \t=]+(?:[^\n]*[ \t])?{short}(?:[ \t]|$)", normalized
        ):
            raise ValueError(f"Found an unmanaged {short} alias. Check ~/.ssh/config.")
        result, host = _worker_route(
            normalized, block, short, host, vm=vm, project=project,
            account=account, released=released, live=live() if live else None,
        )
        remaining = [
            route for _, route, _, scope in _managed_routes(result, short)
            if scope == (project, account)
        ]
        active = host if vm else next(
            (route for route in previous if route in remaining),
            remaining[0] if remaining else None,
        )
        if accounts.invocation_label.get():
            # A temporary launch can install a qualified alias without taking
            # ownership of the default profile's cpu/gpu shortcut.
            active = previous[0] if previous else None
        result = _routes(result, short, active).encode()
        if not vm and result == original:
            return
        with tempfile.TemporaryDirectory(dir=path.parent) as tmp:
            candidate = Path(tmp) / "config"
            candidate.write_bytes(result)
            candidate.chmod(0o600)
            if vm:
                # OpenSSH uses the first value it reads. Global directives and
                # includes before our Host block can override ForwardAgent no.
                prefix = result.partition(f"# BEGIN vp {host}\n".encode())[0]
                if not forward_agent and re.search(
                    rb"(?im)^[ \t]*(?:include|forwardagent)[ \t=]", prefix
                ):
                    for name in (host, short) if active == host else (host,):
                        effective = subprocess.run(
                            check=False,
                            args=["ssh", "-G", "-F", candidate, name],
                            stdin=subprocess.DEVNULL,
                            capture_output=True,
                            text=True,
                            timeout=30,
                        )
                        if (
                            effective.returncode
                            or "forwardagent no" not in effective.stdout.splitlines()
                        ):
                            raise RuntimeError(
                                f"SSH settings override ForwardAgent no for {name}. "
                                "Check global settings in ~/.ssh/config."
                            )
                _verify(_command(candidate, host), vm, short)
            else:
                check = subprocess.run(
                    ["ssh", "-G", "-F", candidate, host],
                    check=False,
                    stdin=subprocess.DEVNULL,
                    capture_output=True,
                    timeout=30,
                    text=True,
                )
                if check.returncode:
                    raise RuntimeError(
                        check.stderr.strip() or f"SSH failed for {short}"
                    )
            if result != original:
                if (path.read_bytes() if path.exists() else b"") != original:
                    raise RuntimeError(
                        "SSH configuration changed during verification. Retry."
                    )
                os.replace(candidate, path)
        return host
    finally:
        os.close(directory)


if __name__ == "__main__":
    _capture(*sys.argv[1:])
