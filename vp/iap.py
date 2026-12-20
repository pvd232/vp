"""Inspect worker IAP access, apply explicit administrator setup and probe live SSH."""

import os
import select
import subprocess
import tempfile

from . import network, progress

ROLE = "roles/iap.tunnelResourceAccessor"
CONDITION = "destination.port == 22"
FIREWALL = "vp-iap-ssh"
IAP_RANGE = "35.235.240.0/20"


def _plan(cloud):
    """Check the tagged default-network ingress rule and IAM grant."""
    commands = []
    rule = cloud.call(f"/global/firewalls/{FIREWALL}", missing=True)
    if rule is None:
        commands.append(
            (
                "compute",
                "firewall-rules",
                "create",
                FIREWALL,
                "--network=default",
                "--direction=INGRESS",
                "--allow=tcp:22",
                f"--source-ranges={IAP_RANGE}",
                f"--target-tags={network.SSH_TAG}",
            )
        )
    elif (
        rule.get("disabled")
        or rule.get("direction") != "INGRESS"
        or not rule.get("network", "").endswith("/global/networks/default")
        or rule.get("sourceRanges") != [IAP_RANGE]
        or rule.get("targetTags") != [network.SSH_TAG]
        or rule.get("allowed") != [{"IPProtocol": "tcp", "ports": ["22"]}]
    ):
        raise ValueError(
            f"Conflicting firewall rule {FIREWALL}. Ask an administrator to review its target and SSH access."
        )

    worker = f"serviceAccount:{cloud.service_account}"
    if not any(
        binding["role"] == ROLE
        and worker in binding["members"]
        and (
            "condition" not in binding
            or binding["condition"].get("expression") == CONDITION
        )
        for binding in network.bindings(cloud)
    ):
        commands.append(
            (
                "projects",
                "add-iam-policy-binding",
                cloud.project,
                f"--member={worker}",
                f"--role={ROLE}",
                f"--condition=title=vp-worker-ssh,expression={CONDITION}",
            )
        )
    return commands


def ready(cloud):
    """Check configured ingress and worker tunnel access without modifying either."""
    return not _plan(cloud)


def setup(cloud):
    """Allow SSH through IAP for this worker. Only an administrator runs setup."""
    progress.stage("Checking worker SSH access")
    return network.apply_setup(cloud, _plan)


def verify(cloud):
    """Check the VM's IAP path against its own SSH endpoint before renting another VM."""
    from .preempt import metadata

    if cloud.account != cloud.service_account:
        raise ValueError("Check the worker tunnel from a vp VM.")
    progress.stage("Verifying worker SSH through IAP")
    name = metadata("instance/name")[0]
    zone = metadata("instance/zone")[0].rsplit("/", 1)[-1]
    command = [
        "gcloud",
        "compute",
        "start-iap-tunnel",
        name,
        "22",
        "--listen-on-stdin",
        "--verbosity=error",
        f"--account={cloud.account}",
        f"--project={cloud.project}",
        f"--zone={zone}",
    ]
    # gcloud can exit zero on a 4033 denial. Require an SSH greeting, without logging in.
    with tempfile.TemporaryFile() as errors:
        with subprocess.Popen(
            command, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=errors
        ) as proc:
            try:
                if select.select([proc.stdout], [], [], 20)[0] and os.read(
                    proc.stdout.fileno(), 64
                ).startswith(b"SSH-"):
                    return
            finally:
                proc.kill()
        errors.seek(0)
        detail = errors.read().decode(errors="replace")
    if "4033" in detail:
        raise RuntimeError(
            f"IAP denied worker SSH in {cloud.project}. If just configured, retry in a minute. {network.ADMIN}"
        )
    lines = detail.strip().splitlines()
    reason = lines[-1][:250] if lines else "No SSH greeting."
    raise RuntimeError(f"Could not verify IAP SSH to {name}. {reason}")
