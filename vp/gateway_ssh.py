"""Run a command on one private VP worker from the persistent gateway."""

import argparse
import getpass
import json
import re
import shlex
import subprocess
import sys
from pathlib import Path

if not __package__:
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from vp import cloud, config, metadata, ownership


class AttachedCloud(cloud.Cloud):
    """Use the attached identity without starting another gcloud process."""

    def refresh(self):
        token, _ = metadata.read("instance/service-accounts/default/token")
        self.token = json.loads(token)["access_token"]


def select(rows, owner, target):
    """Aliases must resolve uniquely. Never select the most recent lease implicitly."""
    matches = []
    for vm in rows:
        labels = vm.get("labels", {})
        name = vm["name"]
        match = re.fullmatch(r"vp-(cpu|gpu)-[0-9]+-[0-9]+", name)
        if not match or target not in (name, match[1]):
            continue
        if (
            vm["status"] != "RUNNING"
            or not ownership.owns(vm, owner)
            or labels.get("workload") != "vp-" + match[1]
            or "vp-tunnel" in labels
            or not re.fullmatch("[a-f0-9]{32}", labels.get("vp-lease", ""))
        ):
            continue
        zone = vm.get("zone", "").split("/")[-1]
        if not re.fullmatch("[1-9][0-9]*", vm.get("id", "")) or not re.fullmatch(
            "[a-z]+-[a-z]+[0-9]+-[a-z]", zone
        ):
            raise ValueError("Invalid worker identity")
        matches.append((name, vm["id"], zone))
    if len(matches) != 1:
        raise ValueError("Expected one SSH worker. Specify its full VP name.")
    return matches[0]


def command(project, user, name, instance_id, zone, remote):
    """Use IAP for transport and pin the SSH host key to the immutable VM ID."""
    if not (
        re.fullmatch("[a-z][a-z0-9-]+", project)
        and re.fullmatch("[a-z_][a-z0-9_-]*", user)
        and re.fullmatch(r"vp-(cpu|gpu)-[0-9]+-[0-9]+", name)
        and re.fullmatch("[1-9][0-9]*", instance_id)
        and re.fullmatch("[a-z]+-[a-z]+[0-9]+-[a-z]", zone)
    ):
        raise ValueError("Unexpected IAP target")
    proxy = shlex.join(
        [
            "/snap/bin/gcloud",
            "compute",
            "start-iap-tunnel",
            name,
            "22",
            "--project=" + project,
            "--zone=" + zone,
            "--listen-on-stdin",
            "--verbosity=error",
            "--quiet",
        ]
    )
    return [
        "ssh",
        "-F",
        "/dev/null",
        "-a",
        "-T",
        "-i",
        str(Path.home() / ".ssh/id_ed25519"),
        "-o",
        "IdentitiesOnly=yes",
        "-o",
        "BatchMode=yes",
        "-o",
        "ConnectTimeout=90",
        "-o",
        "ControlMaster=auto",
        "-o",
        "ControlPath=~/.ssh/vp-" + instance_id,
        "-o",
        "ControlPersist=120",
        "-o",
        "ServerAliveInterval=20",
        "-o",
        "StrictHostKeyChecking=accept-new",
        "-o",
        "HostKeyAlias=vp-" + instance_id,
        "-o",
        "ProxyCommand=" + proxy,
        user + "@" + name,
        remote,
    ]


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("target", help="cpu, gpu or full VP instance name")
    parser.add_argument("command", help="One quoted shell command")
    args = parser.parse_args()
    project, owner = (
        (Path(__file__).resolve().parents[1] / ".gateway-owner").read_text().split()
    )
    if not re.fullmatch("[a-f0-9]{32}", owner):
        parser.error("Invalid gateway owner")
    account = metadata.read("instance/service-accounts/default/email")[0]
    client = AttachedCloud(
        config.Settings(project=project, account=account, service_account=account)
    )
    metadata.worker_project_number(client)
    rows = cloud.instances(
        client,
        "vp-owner",
        owner,
        "name,id,zone,status,labels,metadata/items(key,value)",
    )
    try:
        vm = select(rows, owner, args.target)
        argv = command(project, getpass.getuser(), *vm, args.command)
    except ValueError as error:
        parser.error(str(error))
    raise SystemExit(subprocess.run(argv, check=False).returncode)


if __name__ == "__main__":
    main()
