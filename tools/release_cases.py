"""Observe release requests against independent, local Compute Engine fixtures."""

import hashlib
import json
import tempfile
from copy import deepcopy
from pathlib import Path
from unittest.mock import patch

from vp import leases

PROJECT = "example-project"
ACCOUNT = "operator@example.invalid"
OWNER = hashlib.sha256(f"{PROJECT}\0{ACCOUNT}".encode()).hexdigest()[:32]
TOKEN = "a" * 32
REPOSITORY = "b" * 32
OTHER = "c" * 32


def _fixture(kind="cpu", *, repository=None, builder=False):
    name = f"vp-{kind}-1700000000-123"
    zone = "us-east4-a" if kind == "cpu" else "asia-east1-b"
    link = f"projects/{PROJECT}/zones/{zone}/disks/{name}"
    lease = {
        "project": PROJECT,
        "owner": OWNER,
        "name": name,
        "zone": zone,
        "lease": TOKEN,
        "id": "11",
        "disk_id": "12",
        "status": "allocated",
    }
    items = [{"key": "vp-owner", "value": OWNER}]
    attachments = [{"boot": True, "autoDelete": True, "source": link}]
    vm = {
        "name": name,
        "id": "11",
        "disks": attachments,
        "metadata": {"items": items},
        "labels": {
            "vp-owner": OWNER,
            "vp-lease": TOKEN,
            "workload": f"vp-{kind}",
        },
    }
    disk = {"name": name, "id": "12", "selfLink": link}
    target = None
    if repository:
        lease["repository_id"] = repository
        items.append({"key": "vp-repository", "value": repository})
    if builder:
        lease.update(build_source="projects/example/global/images/base", target_id="13")
        attachments.append(
            {
                "autoDelete": True,
                "deviceName": "image-target",
                "source": link + "-target",
            }
        )
        target = {"name": name + "-target", "id": "13"}
    return {
        "request": [PROJECT, OWNER, name],
        "lease": lease,
        "vm": vm,
        "disk": disk,
        "target": target,
    }


def _fixtures():
    cpu = _fixture()
    repo = _fixture(repository=REPOSITORY)
    gpu = _fixture("gpu")
    builder = _fixture(builder=True)
    yield "cpu", cpu
    yield "repository", repo
    yield "gpu", gpu
    yield "builder", builder
    yield "delete-error", cpu
    yield "unused-target", cpu | {"target": builder["target"]}
    yield "missing-disk", cpu | {"disk": None}
    yield "missing-target", builder | {"target": None}

    lease, vm, disk = cpu["lease"], cpu["vm"], cpu["disk"]
    labels = vm["labels"]
    owner = vm["metadata"]["items"][0]
    bound = repo["vm"]["metadata"]["items"]
    boot = vm["disks"][0]
    target = builder["vm"]["disks"][1]
    different = "vp-cpu-1700000000-456"
    for label, case, field, changes in (
        ("foreign-project", cpu, lease, {"project": "other-project"}),
        ("foreign-owner", cpu, lease, {"owner": OTHER}),
        ("foreign-name", cpu, lease, {"name": different}),
        ("foreign-lease", cpu, lease, {"lease": OTHER}),
        ("vm-name", cpu, vm, {"name": different}),
        ("vm-id", cpu, vm, {"id": "90"}),
        ("owner-label", cpu, labels, {"vp-owner": OTHER}),
        ("lease-label", cpu, labels, {"vp-lease": OTHER}),
        ("workload", gpu, gpu["vm"]["labels"], {"workload": "vp-cpu"}),
        ("missing-owner", cpu, vm["metadata"], {"items": []}),
        ("owner-metadata", cpu, owner, {"value": OTHER}),
        ("duplicate-owner", cpu, vm["metadata"], {"items": [owner, owner]}),
        ("unexpected-repository", cpu, vm["metadata"], {"items": bound}),
        ("missing-repository", repo, repo["vm"]["metadata"], {"items": [owner]}),
        ("foreign-repository", repo, bound[1], {"value": OTHER}),
        (
            "duplicate-repository",
            repo,
            repo["vm"]["metadata"],
            {"items": bound + bound[1:]},
        ),
        ("disk-name", cpu, disk, {"name": different}),
        ("disk-id", cpu, disk, {"id": "90"}),
        ("disk-link", cpu, disk, {"selfLink": "other"}),
        ("no-attachments", cpu, vm, {"disks": []}),
        ("extra-attachment", cpu, vm, {"disks": [boot, target]}),
        ("not-boot", cpu, boot, {"boot": False}),
        ("retained-boot", cpu, boot, {"autoDelete": False}),
        ("missing-attachment", builder, builder["vm"], {"disks": [boot]}),
        ("target-boot", builder, target, {"boot": True}),
        ("target-device", builder, target, {"deviceName": "data"}),
        ("retained-target", builder, target, {"autoDelete": False}),
        ("target-link", builder, target, {"source": "other"}),
        ("target-name", builder, builder["target"], {"name": different}),
        ("target-id", builder, builder["target"], {"id": "90"}),
    ):
        with patch.dict(field, changes):
            yield label, case

    # Vary both copies together to distinguish validity checks from equality.
    for name, case, key, resource in (
        ("vm", cpu, "id", vm),
        ("disk", cpu, "disk_id", disk),
        ("target", builder, "target_id", builder["target"]),
    ):
        for label, value in (
            ("missing", None),
            ("empty", ""),
            ("text", "abc"),
            ("unicode", "１２"),
        ):
            with (
                patch.dict(case["lease"], {key: value}),
                patch.dict(resource, id=value),
            ):
                yield f"{name}-id-{label}", case
    for label, value in (("empty", ""), ("blank", " \t\n\r\v\f")):
        with patch.dict(disk, selfLink=value), patch.dict(boot, source=value):
            yield f"link-{label}", cpu
    for label, token in (("short", "a" * 31), ("nonhex", "g" * 32)):
        with (
            patch.dict(lease, lease=token),
            patch.dict(labels, {"vp-lease": token}),
        ):
            yield f"lease-{label}", cpu


def _source(lease, vm, disk, target):
    """Capture the inputs in protocol order before release can mutate them."""

    def fields(record, keys):
        return [record.get(k) for k in keys.split()] if record is not None else None

    def values(key):
        return [item["value"] for item in vm["metadata"]["items"] if item["key"] == key]

    return [
        fields(
            lease,
            "project owner name zone lease id disk_id repository_id build_source target_id",
        ),
        [
            vm["name"],
            vm.get("id"),
            *fields(vm["labels"], "vp-owner vp-lease workload"),
            values("vp-owner"),
            values("vp-repository"),
            [
                [
                    a.get("boot", False),
                    a["autoDelete"],
                    a["source"],
                    a.get("deviceName"),
                ]
                for a in vm["disks"]
            ],
        ],
        fields(disk, "name id selfLink"),
        fields(target, "name id"),
    ]


class _Cloud:
    project = PROJECT
    account = ACCOUNT
    service_account = "worker@example.invalid"

    def __init__(self, case, name, fail):
        scope = "/zones/" + case["lease"]["zone"]
        self.resources = {
            f"{scope}/instances/{name}": case["vm"],
            f"{scope}/disks/{name}": case["disk"],
            f"{scope}/disks/{name}-target": case["target"],
        }
        self.deletes = []
        self.fail = fail

    def call(self, path, method="GET", body=None, *, missing=False):
        if method == "DELETE":
            self.deletes.append(path)
            if self.fail:
                raise RuntimeError("Simulated delete failure")
            return {}
        if method != "GET" or path not in self.resources:
            raise AssertionError(f"Unexpected request {method} {path}")
        resource = None if self.deletes else self.resources[path]
        if resource is None and not missing:
            raise RuntimeError("Resource absent")
        return deepcopy(resource)

    def wait(self, scope, operation):
        return {}


def cases():
    """Yield the original inputs and the complete DELETE trace for each release."""
    for label, inputs in _fixtures():
        case = deepcopy(inputs)
        request = case.pop("request")
        name = request[2]
        cloud = _Cloud(case, name, label == "delete-error")
        source = _source(**case)
        with (
            tempfile.TemporaryDirectory() as tmp,
            patch.object(leases, "STATE", Path(tmp)),
        ):
            path = Path(tmp) / OWNER / (name + ".json")
            path.parent.mkdir()
            path.write_text(json.dumps(case["lease"]))
            try:
                leases.release(cloud, name)
            except (RuntimeError, ValueError):
                # A failed API call can still have issued a DELETE.
                pass
        yield label, source, request, cloud.deletes
