"""Compare worker setup, discovery, reservations and CPU images with Lean."""

import itertools
import json
import subprocess
import sys
from pathlib import Path
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from vp import gcp_setup, lifecycle, network, project, worker
from vp.cloud import ApiError
from vp.ownership import owner_id
from tests.test_gcp_setup import PLANNING, Fixture

ROOT = Path(__file__).resolve().parents[1]


def snapshots(values):
    for size in range(4):
        yield from itertools.product(values, repeat=size)


def setup():
    """Observe the actual IAM commands issued by administrator setup."""
    for reader, role, bound in itertools.product(
        ("inventory", "planning"), ("missing", "reader", "conflict"), (False, True)
    ):
        yield [role, bound], setup_result(reader, role, bound)


def setup_result(reader, role, bound):
    cloud = Fixture()
    names = {
        "inventory": "vpWorkerInventory",
        "planning": "vpWorkerPlanning",
    }
    permissions = PLANNING if reader == "planning" else ("compute.instances.list",)
    grants = {
        key: {
            "role": f"projects/{cloud.project}/roles/{name}",
            "members": ["serviceAccount:" + cloud.service_account],
        }
        for key, name in names.items()
    }
    grant = grants[reader]
    policy = [g for key, g in grants.items() if key != reader or bound]
    field = reader + "_role"
    if role == "missing":
        setattr(cloud, field, None)
    elif role == "conflict":
        setattr(cloud, field, {"includedPermissions": ["compute.instances.delete"]})
    changes = []

    def record(client, *args):
        if args == (
            "iam",
            "roles",
            "create",
            names[reader],
            "--title=" + names[reader],
            "--stage=GA",
            "--permissions=" + ",".join(permissions),
        ):
            setattr(client, field, {"includedPermissions": list(permissions)})
            changes.append("create")
        elif args == (
            "projects",
            "add-iam-policy-binding",
            client.project,
            "--member=" + grant["members"][0],
            "--role=" + grant["role"],
            "--condition=None",
        ):
            policy.append(grant)
            changes.append("bind")
        else:
            raise AssertionError(args)

    with (
        patch.object(network, "bindings", return_value=policy),
        patch.object(network, "_gcloud", side_effect=record),
    ):
        rows = gcp_setup.initialize(cloud, apply=True)
    row = next(r for r in rows if r["name"] == "worker " + reader)
    if row["status"] != "ok" and changes:
        raise AssertionError("Failed setup changed the policy")
    return changes if row["status"] == "ok" else None


def inventory():
    """Drive the production inventory through populated, empty and failed pages."""
    cloud = Fixture()
    owner = owner_id(cloud)
    vm = {
        "zone": "zones/us-west4-a",
        "id": "1",
        "labels": {
            "vp-owner": owner,
            "workload": "vp-cpu",
            "vp-lease": "1" * 32,
        },
        "metadata": {"items": [{"key": "vp-owner", "value": owner}]},
    }
    for earlier in snapshots([False, True]):
        for last in ("empty", "populated", "denied", "partial", "warning"):
            pages, inputs = [], []
            for i, present in enumerate((*earlier, last == "populated")):
                rows = [f"vp-cpu-1-{i}"] if present else []
                page = {
                    "items": {
                        "zone": {"instances": [dict(vm, name=name) for name in rows]}
                    }
                }
                if i < len(earlier):
                    page["nextPageToken"] = str(i)
                    inputs.append(["more", rows])
                else:
                    inputs.append(["last", rows])
                pages.append(page)
            if last in ("denied", "partial", "warning"):
                inputs[-1] = ["failed", []]
                pages[-1] = {
                    "denied": ApiError(403, "denied"),
                    "partial": {"unreachables": ["zone"]},
                    "warning": {
                        "items": {"zone": {"warning": {"code": "UNREACHABLE"}}}
                    },
                }[last]
            with (
                patch.object(cloud, "call", side_effect=pages),
                patch.object(subprocess, "check_output", return_value=b"[]"),
            ):
                try:
                    observed = [vm["name"] for vm in lifecycle.inventory(cloud)]
                except (RuntimeError, ValueError):
                    observed = None
            yield inputs, observed


def reservations():
    def holder(vm):
        return [vm["name"], vm.get("id")]

    vm = {"name": "worker", "id": "1", "labels": {"vp-tunnel": "test"}}
    missing = {k: v for k, v in vm.items() if k != "id"}
    for seen in snapshots([vm, dict(vm, id="2"), dict(vm, name="other"), missing]):
        pages = [
            {"items": {"zone": {"instances": [v]}}, "nextPageToken": str(i)}
            for i, v in enumerate(seen)
        ]
        rows = list(map(holder, seen))
        for lease in (None, vm, missing):
            cloud = Mock(call=Mock(side_effect=[*pages, {}]))
            try:
                worker.check_tunnel(cloud, "test", lease=lease)
                result = True
            except ValueError:
                result = False
            yield [holder(lease) if lease else None, rows], result


def images():
    family = "vp-demo-cpu"
    flags = list(itertools.product([True, False], repeat=2))
    for seen in snapshots(flags):
        items = []
        outcomes = {None: None}
        for i, (verified, tools) in enumerate(seen):
            name = f"{family}-{i:016x}"
            labels = {"managed-by": "vp", "verified": "yes" if verified else "no"}
            if tools:
                labels["tunnel"] = "yes"
            items.append(
                {
                    "name": name,
                    "selfLink": name,
                    "family": family,
                    "labels": labels,
                    "creationTimestamp": str(9 - i),
                    "status": "READY",
                }
            )
            outcomes[name] = [verified, tools]
        for requested in (True, False):
            cloud = Mock(call=Mock(return_value={"items": items}))
            link = project.selected(cloud, "demo", with_tunnel=requested)
            yield [requested, seen], outcomes[link]


def check():
    cases = {fn.__name__: list(fn()) for fn in (setup, inventory, reservations, images)}
    inputs = {name: [x for x, _ in rows] for name, rows in cases.items()}
    subprocess.run(["lake", "build", "workerCheck"], cwd=ROOT / "lean", check=True)
    response = subprocess.check_output(
        [ROOT / "lean/.lake/build/bin/workerCheck"], input=json.dumps(inputs), text=True
    )
    expected = json.loads(response)
    for name, rows in cases.items():
        for (data, observed), answer in zip(rows, expected[name], strict=True):
            if observed != answer:
                raise ValueError(f"{name} {data}: Python {observed}, Lean {answer}")
        print(f"{name} · {len(rows)} decisions agree")


if __name__ == "__main__":
    check()
