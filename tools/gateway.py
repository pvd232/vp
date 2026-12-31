"""Provision the persistent private VP gateway from a Mac with gcloud.

Run python3 tools/gateway.py --project PROJECT_ID --tunnel SECRET_NAME [--spot].
The VPC, subnet, NAT, IAP access, service account and tunnel secret must exist.
Rerun with the same options to start a stopped gateway or retry installation.
Only the gateway's SSH public key is written to stdout.
"""

import argparse
import json
import re
import shlex
import subprocess
import sys
import tempfile
import time
from pathlib import Path

if not __package__:
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from vp import accounts, config, network, worker
from vp.ownership import attribute, owner_id

NAME = "vp-gateway"
REGION = "us-central1"
ZONE = f"{REGION}-a"
SCOPE = "https://www.googleapis.com/auth/cloud-platform"


class GatewayError(RuntimeError):
    """Only fixed, operator-facing messages may reach the terminal."""


def compute(*args, stdin=subprocess.DEVNULL, timeout=180):
    """Keep provider diagnostics and remote output out of the terminal."""
    result = subprocess.run(
        ["gcloud", "compute", *args],
        stdin=stdin,
        capture_output=True,
        timeout=timeout,
        check=False,
    )
    if result.returncode:
        raise GatewayError(f"Gateway {args[0]} {args[1]} failed")
    return result.stdout


def service_account(project):
    return f"{NAME}@{project}.iam.gserviceaccount.com"


def zone_path(project):
    return f"/projects/{project}/zones/{ZONE}"


def scope(launcher):
    return [f"--project={launcher.project}", f"--account={launcher.account}", "--quiet"]


def zonal(launcher, *args):
    return [*args, NAME, *scope(launcher), f"--zone={ZONE}"]


def managed(vm, launcher, label):
    labels = vm.get("labels") or {}
    return (
        labels.get("vp-gateway") == "managed"
        and labels.get("vp-gateway-owner") == owner_id(launcher)
        and labels.get("vp-tunnel") == label
    )


def inventory(launcher, label):
    """Distinguish a successful empty inventory from a failed lookup."""
    rows = json.loads(
        compute(
            "instances",
            "list",
            *scope(launcher),
            f"--filter=(name={NAME} OR labels.vp-tunnel={label})",
            "--format=json(name,id,zone,labels)",
        )
    )
    if not isinstance(rows, list):
        raise TypeError("Invalid instance inventory")
    if not rows:
        return None
    if (
        len(rows) != 1
        or not re.fullmatch(r"[1-9][0-9]*", rows[0]["id"])
        or rows[0]["name"] != NAME
        or not rows[0]["zone"].endswith(zone_path(launcher.project))
        or not managed(rows[0], launcher, label)
    ):
        raise GatewayError("Gateway ownership or tunnel reservation mismatch")
    return rows[0]["id"]


def require_exclusive(launcher, label, instance_id):
    if inventory(launcher, label) != instance_id:
        raise GatewayError("Gateway inventory changed before installation")


def new_stack(launcher, ipv6):
    """Select the address families of a new gateway from its dedicated subnet."""
    subnet = json.loads(
        compute(
            "networks",
            "subnets",
            "describe",
            NAME,
            *scope(launcher),
            f"--region={REGION}",
            "--format=json(selfLink,network,stackType,ipv6AccessType)",
        )
    )
    project = f"/projects/{launcher.project}"
    if not (
        subnet["selfLink"].endswith(f"{project}/regions/{REGION}/subnetworks/{NAME}")
        and subnet["network"].endswith(f"{project}/global/networks/{NAME}")
    ):
        raise GatewayError("Unexpected gateway subnet")
    stack = subnet.get("stackType", "IPV4_ONLY")
    access = subnet.get("ipv6AccessType")
    if stack == "IPV4_IPV6" and access == "EXTERNAL":
        return ipv6 is not False
    if stack == "IPV4_ONLY" and not access and not ipv6:
        return False
    raise GatewayError("Gateway subnet does not support the requested IP configuration")


def create(launcher, spot, label, ipv6):
    schedule = (
        [
            "--provisioning-model=SPOT",
            "--instance-termination-action=STOP",
            "--maintenance-policy=TERMINATE",
            "--no-restart-on-failure",
        ]
        if spot
        else ["--provisioning-model=STANDARD", "--restart-on-failure"]
    )
    result = compute(
        *zonal(launcher, "instances", "create"),
        "--machine-type=e2-micro",
        f"--network={NAME}",
        f"--subnet={NAME}",
        "--no-address",
        *(
            ["--stack-type=IPV4_IPV6", "--ipv6-network-tier=PREMIUM"]
            if ipv6
            else ["--stack-type=IPV4_ONLY"]
        ),
        f"--tags={network.SSH_TAG}",
        f"--service-account={service_account(launcher.project)}",
        "--scopes=cloud-platform",
        "--metadata=block-project-ssh-keys=TRUE",
        f"--labels=vp-gateway=managed,vp-tunnel={label},vp-gateway-owner={owner_id(launcher)}",
        "--image-project=ubuntu-os-cloud",
        "--image-family=ubuntu-2404-lts-amd64",
        "--boot-disk-size=15GB",
        "--boot-disk-type=pd-standard",
        "--no-boot-disk-auto-delete",
        *schedule,
        "--format=value(id)",
        timeout=360,
    )
    return result.decode().strip()


def existing_stack(nic, ipv6):
    """Preserve the observed stack unless the operator requires a specific one."""
    stack = nic.get("stackType", "IPV4_ONLY")
    access = nic.get("ipv6AccessType")
    configs = nic.get("ipv6AccessConfigs", [])
    if stack == "IPV4_ONLY" and not access and not configs:
        dual = False
    elif (
        stack == "IPV4_IPV6"
        and access == "EXTERNAL"
        and len(configs) == 1
        and configs[0].get("type") == "DIRECT_IPV6"
        and configs[0].get("networkTier", "PREMIUM") == "PREMIUM"
        and configs[0].get("externalIpv6PrefixLength", 96) == 96
        and not configs[0].get("natIP")
    ):
        dual = True
    else:
        raise GatewayError("Unexpected gateway IPv6 configuration")
    if (
        nic.get("accessConfigs")
        or nic.get("ipv6Address")
        or nic.get("internalIpv6PrefixLength")
        or nic.get("aliasIpv6Ranges")
        or (ipv6 is not None and ipv6 != dual)
    ):
        raise GatewayError("Gateway IP configuration mismatch")
    return dual


def verify(launcher, instance_id, spot, label, ipv6):
    """Refuse unrelated VMs and drift before starting a VM or copying files."""
    vm = json.loads(compute(*zonal(launcher, "instances", "describe"), "--format=json"))
    project = launcher.project
    schedule = vm["scheduling"]
    (nic,) = vm["networkInterfaces"]
    (account,) = vm["serviceAccounts"]
    (boot,) = vm["disks"]
    if not (
        re.fullmatch(r"[1-9][0-9]*", instance_id)
        and vm["id"] == instance_id
        and vm["name"] == NAME
        and vm["zone"].endswith(zone_path(project))
        and managed(vm, launcher, label)
        and vm["machineType"].endswith("/machineTypes/e2-micro")
        and account["email"] == service_account(project)
        and account["scopes"] == [SCOPE]
        and nic["network"].endswith(f"/projects/{project}/global/networks/{NAME}")
        and nic["subnetwork"].endswith(
            f"/projects/{project}/regions/{REGION}/subnetworks/{NAME}"
        )
        and attribute(vm, "block-project-ssh-keys") == "TRUE"
        and schedule["provisioningModel"] == ("SPOT" if spot else "STANDARD")
        and schedule["automaticRestart"] is (not spot)
        and schedule.get("instanceTerminationAction", "STOP") == "STOP"
        and not schedule.get("maxRunDuration")
        and not schedule.get("terminationTime")
        and boot["boot"] is True
        and boot["autoDelete"] is False
        and boot["source"].endswith(f"{zone_path(project)}/disks/{NAME}")
    ):
        raise GatewayError("Refusing unmanaged or mismatched gateway")
    dual = existing_stack(nic, ipv6)
    disk = json.loads(compute(*zonal(launcher, "disks", "describe"), "--format=json"))
    if not (
        disk["selfLink"] == boot["source"]
        and disk["type"].endswith("/diskTypes/pd-standard")
        and str(disk["sizeGb"]) == "15"
        and "/projects/ubuntu-os-cloud/global/images/ubuntu-2404-"
        in disk["sourceImage"]
    ):
        raise GatewayError("Unexpected gateway boot disk")
    return vm["status"], dual


# Run as the IAP login user. Stage the distribution separately so a failed
# download cannot leave a half-installed terminal blocking all future retries.
INSTALL = r"""
set -eu
umask 077
test "$(hostname -s)" = vp-gateway
test "$(curl -fsS --noproxy '*' -H 'Metadata-Flavor: Google' http://metadata.google.internal/computeMetadata/v1/instance/id)" = "$1"
export PATH=/snap/bin:/usr/bin:/bin
/snap/bin/gcloud --version </dev/null >/dev/null
mkdir -p "$HOME/tools/vp" "$HOME/.ssh"
cd "$HOME/tools/vp"
test "$(pwd -P)" = "$HOME/tools/vp"
exec 9<.
flock -w 120 9
stage=$(mktemp -d "$PWD/.gateway.XXXXXXXX")
trap 'rm -rf -- "$stage"' EXIT
test ! -L .gateway-id
test ! -L .gateway-owner
printf '%s\n' "$3" > "$stage/owner"
if [ -e .gateway-owner ]; then cmp -s .gateway-owner "$stage/owner"; fi
if [ -e .gateway-id ]; then
    test "$(cat .gateway-id)" = "$1"
else
    test ! -e vp && test ! -e terminal || exit 1
fi
tar -xf - -C "$stage"
unit=/etc/systemd/system/vp-tunnel.service
test ! -L "$unit"
if [ -e "$unit" ]; then
    # Older installs can leave a root-only unit or stop before daemon-reload.
    /usr/bin/python3 -IB - "$stage" "$(id -un)" "$2" > "$stage/unit" <<'PY'
import sys
sys.path.insert(0, sys.argv[1])
from vp.tunnel import unit
sys.stdout.write(unit(sys.argv[2], sys.argv[3]))
PY
    sudo -n cmp -s "$unit" "$stage/unit"
    sudo -n chmod 0644 "$unit"
    sudo -n systemctl daemon-reload
fi
if [ ! -e .gateway-id ]; then
    printf '%s\n' "$1" > "$stage/id"
    mv "$stage/id" .gateway-id
fi
if [ ! -e .gateway-owner ]; then mv "$stage/owner" .gateway-owner; fi
if [ ! -e terminal ]; then
    /usr/bin/python3 -IB "$stage/vp/scripts/tunnel_tools.py" install "$stage/terminal" >/dev/null
    mv "$stage/terminal" terminal
fi
if [ -e vp ]; then mv vp "$stage/previous"; fi
if ! mv "$stage/vp" vp; then
    if [ -e "$stage/previous" ]; then mv "$stage/previous" vp; fi
    exit 1
fi
mkdir -p "$HOME/.local/bin"
cat > "$stage/vp-worker" <<'SH'
#!/bin/sh
exec /usr/bin/python3 -IB "$HOME/tools/vp/vp/gateway_ssh.py" "$@"
SH
chmod 700 "$stage/vp-worker"
mv "$stage/vp-worker" "$HOME/.local/bin/vp-worker"
key="$HOME/.ssh/id_ed25519"
test ! -L "$key"
test ! -L "$key.pub"
if [ ! -e "$key" ]; then
    test ! -e "$key.pub"
    ssh-keygen -q -t ed25519 -N '' -f "$key" </dev/null
fi
public=$(ssh-keygen -y -P '' -f "$key")
case "$public" in ssh-ed25519\ *) ;; *) exit 1 ;; esac
printf '%s\n' "$public" | cut -d ' ' -f 1,2 > "$stage/public"
if [ ! -e "$key.pub" ]; then cp "$stage/public" "$key.pub"; fi
cut -d ' ' -f 1,2 "$key.pub" | cmp -s - "$stage/public"
# Only the unit written by sudo tee needs to be readable across users.
(umask 022; /usr/bin/python3 -IB vp/tunnel.py setup "$2" "$1" >/dev/null)
sudo -n systemctl enable --quiet vp-tunnel.service
systemctl is-active --quiet vp-tunnel.service
cat "$stage/public"
"""


def install(launcher, archive, instance_id, resource, owner):
    ssh = [*zonal(launcher, "ssh"), "--tunnel-through-iap"]
    flags = ["--", "-a", "-T", "-o", "BatchMode=yes", "-o", "ConnectTimeout=15"]
    deadline = time.monotonic() + 240
    while True:
        try:
            compute(*ssh, "--command=test -x /snap/bin/gcloud", *flags, timeout=45)
            break
        except (GatewayError, subprocess.TimeoutExpired):
            if time.monotonic() >= deadline:
                raise GatewayError(
                    "Check IAP SSH and the image's gcloud snap"
                ) from None
            time.sleep(4)
    command = shlex.join(
        [
            "bash",
            "-c",
            INSTALL,
            "gateway",
            instance_id,
            resource,
            f"{launcher.project} {owner}",
        ]
    )
    # IAP readiness can take minutes. Recheck the reservation before sending bytes.
    require_exclusive(launcher, worker.tunnel_label(resource), instance_id)
    with archive.open("rb") as stream:
        output = compute(
            *ssh, "--command=" + command, *flags, stdin=stream, timeout=1200
        )
    if not re.fullmatch(
        rb"ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAI[A-P][A-Za-z0-9+/]{42}\n?", output
    ):
        raise GatewayError("Expected the gateway SSH public key")
    return output.decode().strip()


def provision(project, spot, tunnel, ipv6=None):
    if not tunnel or tunnel.startswith(("sk-", "tunnel_")):
        raise GatewayError("Supply a Secret Manager name with --tunnel")
    # Resolve without a project override so a flag cannot change the profile.
    launcher = config.resolve()
    if not project or launcher.project != project:
        raise GatewayError("--project must match the selected VP profile project")
    if (
        not launcher.account
        or launcher.account.lower() == launcher.service_account.lower()
    ):
        raise GatewayError("Select a launcher profile for the gateway project")
    resource = launcher.tunnel_resource(tunnel)
    owner = owner_id(launcher)
    label = worker.tunnel_label(resource)
    with accounts.credentials(launcher), tempfile.TemporaryDirectory() as tmp:
        archive = worker.package(Path(tmp))
        instance_id = inventory(launcher, label)
        if instance_id is None:
            ipv6 = new_stack(launcher, ipv6)
            instance_id = create(launcher, spot, label, ipv6)
        status, ipv6 = verify(launcher, instance_id, spot, label, ipv6)
        if status == "TERMINATED":
            compute(*zonal(launcher, "instances", "start"), timeout=360)
            status, _ = verify(launcher, instance_id, spot, label, ipv6)
        if status != "RUNNING":
            raise GatewayError("Gateway is not running. Retry once its state settles")
        require_exclusive(launcher, label, instance_id)
        return install(launcher, archive, instance_id, resource, owner)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    parser.add_argument(
        "--project",
        required=True,
        metavar="PROJECT_ID",
        help="Project selected in the current VP profile",
    )
    parser.add_argument("--spot", action="store_true", help="Stop on Spot preemption")
    parser.add_argument(
        "--ipv6",
        action=argparse.BooleanOptionalAction,
        default=None,
        help="Require external IPv6 or IPv4 only. By default, keep the current "
        "stack or use external IPv6 on a new VM when the subnet supports it.",
    )
    parser.add_argument(
        "--tunnel",
        required=True,
        metavar="SECRET_NAME",
        help="Existing tunnel secret name in the selected project",
    )
    args, extra = parser.parse_known_args(argv)
    if extra:
        parser.error("Unexpected gateway arguments")
    try:
        public = provision(args.project, args.spot, args.tunnel, args.ipv6)
    except GatewayError as error:
        parser.exit(1, f"{error}\n")
    except (
        OSError,
        RuntimeError,
        subprocess.SubprocessError,
        ValueError,
        KeyError,
        TypeError,
        AttributeError,
    ):
        parser.exit(
            1, "Check gateway identity, configuration, gcloud and IAP access.\n"
        )
    print(public)


if __name__ == "__main__":
    main()
