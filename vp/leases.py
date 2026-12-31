"""Bounded placement and immutable ownership checks for one disposable VM."""

import datetime as dt
import json
import os
import re
import secrets
import socket
import sys
import time
import uuid
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from . import capacity_advisor as advisor
from . import network, pricing, progress, regional
from .cloud import ApiError, error_message
from .ownership import attribute, owner_id, owns
from .ssh_config import PREFIX, role

STATE = Path.home() / ".local/state/vp/leases"
NOTICE_SECONDS = 120
IMAGES = {
    "cpu": "projects/ubuntu-os-cloud/global/images/family/ubuntu-2404-lts-amd64",
    "gpu": "projects/deeplearning-platform-release/global/images/common-cu129-ubuntu-2404-nvidia-580-v20261208",
}


def timestamp(value):
    """Convert a Compute Engine timestamp to Unix seconds."""
    return int(dt.datetime.fromisoformat(value).timestamp())


def deadline(vm):
    """Read the provider cutoff or derive it from the current boot."""
    schedule = vm.get("scheduling", {})
    cutoff = (
        vm.get("resourceStatus", {}).get("scheduling", {}).get("terminationTimestamp")
        or schedule.get("terminationTime")
        or vm.get("terminationTimestamp")
    )
    if cutoff:
        return timestamp(cutoff)
    return timestamp(vm["lastStartTimestamp"]) + int(
        schedule["maxRunDuration"]["seconds"]
    )


def path_for(name, owner):
    """Resolve a generated vp VM name to its lease path."""
    role(name)
    if not re.fullmatch("[0-9a-f]{32}", owner):
        raise ValueError("Invalid lease owner")
    return STATE / owner / (name + ".json")


def save(record):
    """Atomically persist ownership, placement and runtime information."""
    path = path_for(record["name"], record["owner"])
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(record, indent=2) + "\n")
    if "handoff" in record:
        with tmp.open("rb") as saved:
            os.fsync(saved.fileno())
    os.replace(tmp, path)
    if "handoff" in record:
        fd = os.open(path.parent, os.O_RDONLY)
        try:
            os.fsync(fd)
        finally:
            os.close(fd)


def insert_body(
    req,
    name,
    lease,
    zone,
    subnet,
    *,
    service_account,
    owner,
    repository_id=None,
    tunnel_label=None,
    queue_seconds=0,
):
    """Build a bounded private VM with an auto-deleted boot disk."""
    scheduling = {
        "provisioningModel": req.model,
        "automaticRestart": False,
        "instanceTerminationAction": "DELETE",
        "maxRunDuration": {"seconds": str(req.seconds)},
    }
    if req.model == "SPOT":
        scheduling["preemptionNoticeDuration"] = {"seconds": str(NOTICE_SECONDS)}
    if req.model != "STANDARD" or req.kind == "gpu":
        scheduling["onHostMaintenance"] = "TERMINATE"
    disk_type = "hyperdisk-balanced" if req.machine.startswith("g4-") else "pd-balanced"
    body = {
        "name": name,
        "tags": {"items": [network.SSH_TAG]},
        "machineType": f"zones/{zone}/machineTypes/{req.machine}",
        "labels": {
            "workload": PREFIX[req.kind],
            "vp-lease": lease,
            "vp-owner": owner,
        },
        "metadata": {"items": [{"key": "vp-owner", "value": owner}]},
        "disks": [
            {
                "boot": True,
                "autoDelete": True,
                "initializeParams": {
                    "diskName": name,
                    "diskSizeGb": str(req.disk),
                    "sourceImage": req.image or IMAGES[req.kind],
                    "diskType": f"zones/{zone}/diskTypes/{disk_type}",
                },
            }
        ],
        "networkInterfaces": [{"subnetwork": subnet}],
        "serviceAccounts": [
            {
                "email": service_account,
                "scopes": ["https://www.googleapis.com/auth/cloud-platform"],
            }
        ],
        "scheduling": scheduling,
    }
    if tunnel_label:
        body["labels"]["vp-tunnel"] = tunnel_label
    if repository_id:
        body["metadata"]["items"].append(
            {"key": "vp-repository", "value": repository_id}
        )
    # The parent holds the only local lease for a nested worker.
    parent = socket.gethostname().split(".")[0]
    try:
        role(parent)
    except ValueError:
        pass
    else:
        body["labels"]["vp-parent"] = parent
    if req.build_source or req.test_image:
        # Setup machines only need public packages. Give them no cloud identity.
        del body["serviceAccounts"]
    elif not service_account:
        raise ValueError("Configure a worker service account before provisioning.")
    if req.build_source:
        body["disks"].append(
            {
                "boot": False,
                "deviceName": "image-target",
                "autoDelete": True,
                "initializeParams": {
                    **body["disks"][0]["initializeParams"],
                    "diskName": name + "-target",
                    "sourceImage": req.build_source,
                },
            }
        )
    if req.cache_image:
        body["disks"].append(
            {
                "boot": False,
                "deviceName": "environment-cache",
                "mode": "READ_WRITE",
                "autoDelete": True,
                "initializeParams": {
                    **body["disks"][0]["initializeParams"],
                    "diskName": name + "-cache",
                    "diskSizeGb": str(req.cache_disk_gib),
                    "sourceImage": req.cache_image,
                },
            }
        )
    if req.accelerator:
        body["guestAccelerators"] = [
            {
                "acceleratorType": f"zones/{zone}/acceleratorTypes/{req.accelerator}",
                "acceleratorCount": req.accelerator_count,
            }
        ]
    if req.kind == "gpu":
        body["metadata"]["items"].append(
            {"key": "install-nvidia-driver", "value": "True"}
        )
    if req.model == "FLEX_START":
        body["params"] = {"requestValidForDuration": {"seconds": str(queue_seconds)}}
        body["reservationAffinity"] = {"consumeReservationType": "NO_RESERVATION"}
    return body


def resources(cloud, scope, name):
    """Fetch the VM and matching boot disk in one project and zone."""
    return (
        cloud.call(f"{scope}/instances/{name}", missing=True),
        cloud.call(f"{scope}/disks/{name}", missing=True),
    )


def _nonblank(value):
    return isinstance(value, str) and bool(value.strip(" \t\n\r\v\f"))


def check_lease(record, name, *, project, owner):
    """Reject foreign records before using their zone or contacting a worker."""
    if (
        not isinstance(record, dict)
        or record.get("name") != name
        or not _nonblank(project)
        or record.get("project") != project
        or record.get("owner") != owner
    ):
        raise RuntimeError("Wrong lease for this project and account")


def matches_resource(resource, name, expected_id):
    """Compute resource IDs are decimal strings, including on the stored lease."""
    return (
        isinstance(resource, dict)
        and isinstance(expected_id, str)
        and expected_id.isascii()
        and expected_id.isdecimal()
        and resource.get("name") == name
        and resource.get("id") == expected_id
    )


def _image_path(url):
    """Canonical project/image resource name, independent of API URL spelling."""
    return re.sub(r"^https://[^/]+/compute/v1/", "", url)


def cache_image_identity(cloud, req):
    """Admit only a ready, verified, project-owned image of the expected size/ID."""
    from . import project

    path = _image_path(req.cache_image)
    prefix = f"projects/{cloud.project}/global/images/"
    if not path.startswith(prefix):
        raise ValueError("Environment cache image must belong to the active project")
    name = path.removeprefix(prefix)
    image = cloud.call("/global/images/" + name, missing=True)
    if (
        not project.matches(image)
        or image.get("name") != name
        or image["labels"].get("verified") != "yes"
        or image["labels"].get("environment-cache") != "yes"
        or _image_path(image.get("selfLink", "")) != path
        or not matches_resource(image, name, image.get("id"))
        or req.cache_image_id is not None
        and image["id"] != req.cache_image_id
        or not str(image.get("diskSizeGb", "")).isdecimal()
        or int(image["diskSizeGb"]) > req.cache_disk_gib
    ):
        raise RuntimeError(
            "Environment cache image is unverified, replaced or too large"
        )
    return image["id"]


def cache_disk_name(record):
    """The provider chooses the secondary disk name during regional admission."""
    name = record["name"]
    disk = record.get("cache_disk_name", name + "-cache")
    if disk not in (name + "-cache", name + "-1"):
        raise RuntimeError("Unexpected cache disk name in lease")
    return disk


def verify_cache_disk(cloud, record, *, origin=False):
    """Verify the pinned, attached disposable cache disk before acting on its VM."""
    if not record.get("cache_image"):
        return
    name = cache_disk_name(record)
    disk = cloud.call(f"/zones/{record['zone']}/disks/{name}", missing=True)
    if not matches_resource(disk, name, record.get("cache_disk_id")):
        raise RuntimeError("Environment cache disk was replaced or disappeared")
    if origin and (
        disk.get("sourceImageId") != record["cache_image_id"]
        or _image_path(disk.get("sourceImage", ""))
        != _image_path(record["cache_image"])
        or str(disk.get("sizeGb")) != str(record["cache_disk_gib"])
    ):
        raise RuntimeError("Granted environment cache disk differs from request")


def _attached(attachment, source, *, boot):
    """Compute can omit boot on a secondary disk. Auto-delete must be explicit."""
    return (
        isinstance(attachment, dict)
        and attachment.get("boot", False) is boot
        and attachment.get("autoDelete") is True
        and attachment.get("source") == source
    )


def verify(record, vm, disk, *, project, owner):
    """Require the expected project, worker label, lease and disk identities."""
    name = record["name"]
    check_lease(record, name, project=project, owner=owner)
    if not matches_resource(vm, name, record.get("id")) or not matches_resource(
        disk, name, record.get("disk_id")
    ):
        raise RuntimeError("Instance or disk identity changed, refusing to act")

    labels = vm.get("labels")
    attachments = vm.get("disks")
    stage = record.get("handoff")
    attached = bool(stage and not stage.get("detached"))
    link = disk.get("selfLink")
    if (
        not isinstance(labels, dict)
        or not owns(vm, owner)
        or attribute(vm, "vp-repository") != record.get("repository_id")
        or labels.get("workload") != PREFIX[role(name)]
        or not isinstance(record.get("lease"), str)
        or not re.fullmatch("[0-9a-f]{32}", record["lease"])
        or labels.get("vp-lease") != record["lease"]
        or not _nonblank(link)
        or not isinstance(attachments, list)
        or len(attachments)
        != (2 if record.get("build_source") or record.get("cache_image") else 1)
        + int(attached)
        or not _attached(attachments[0], link, boot=True)
    ):
        raise RuntimeError("Instance or disk identity changed, refusing to act")
    if attached:
        regional.check_attachment(stage, attachments[-1])
    if record.get("build_source"):
        extra = attachments[1]
        if (
            not _attached(extra, link + "-target", boot=False)
            or extra.get("deviceName") != "image-target"
        ):
            raise RuntimeError("Image target changed, refusing to act")
    if record.get("cache_image"):
        extra = attachments[1]
        if (
            not _attached(
                extra, link + cache_disk_name(record).removeprefix(name), boot=False
            )
            or extra.get("deviceName") != "environment-cache"
            or extra.get("mode", "READ_WRITE") != "READ_WRITE"
        ):
            raise RuntimeError("Environment cache attachment changed, refusing to act")


def _vm_label(record):
    if record.get("build_source"):
        return "temporary image builder"
    if record.get("test_image"):
        return "temporary image verifier"
    return role(record["name"]).upper() + " worker"


def release(cloud, name, *, require_absent=False):
    """Delete a verified worker and confirm removal of its attached disks."""
    progress.stage("Checking VM and disk ownership")
    owner = owner_id(cloud)
    path = path_for(name, owner)
    if not path.is_file():
        raise RuntimeError("No local lease for this project and account.")
    record = json.loads(path.read_text())
    check_lease(record, name, project=cloud.project, owner=owner)
    scope = "/zones/" + record["zone"]

    def release_resources():
        vm, disk = resources(cloud, scope, name)
        if require_absent and vm:
            # A later disappearance cannot restore evidence from before this sighting.
            if record.get("handoff", {}).pop("empty_save", None) is not None:
                save(record)
            raise RuntimeError("GPU is present again. Retry release for a fresh save.")
        return vm, disk

    vm, disk = release_resources()
    if vm:
        verify(record, vm, disk, project=cloud.project, owner=owner)
        if record.get("build_source"):
            target = cloud.call(f"{scope}/disks/{name}-target")
            if not matches_resource(target, name + "-target", record.get("target_id")):
                raise RuntimeError("Image target disk was replaced")
        verify_cache_disk(cloud, record)
        if "handoff" in record and not record["handoff"].get("detached"):
            regional.verify_gpu(cloud, record, vm)
        progress.stage(f"Deleting {_vm_label(record)} in {record['zone']}")
        op = cloud.call(f"{scope}/instances/{name}", "DELETE")
        result = cloud.wait(scope, op)
        if result.get("error"):
            raise RuntimeError(error_message(result["error"]))
    elif record["status"] == "requesting":
        raise RuntimeError(f"Create outcome still unknown. Inspect {path}")
    progress.stage(f"Confirming removal of {_vm_label(record)} and disks")
    for _ in range(30):
        vm, disk = release_resources()
        if vm:
            progress.stage("Waiting for VM removal")
        elif disk:
            progress.stage("Waiting for boot disk removal")
        elif record.get("build_source") and cloud.call(
            f"{scope}/disks/{name}-target", missing=True
        ):
            progress.stage("Waiting for image disk removal")
        elif record.get("cache_image") and cloud.call(
            f"{scope}/disks/{cache_disk_name(record)}", missing=True
        ):
            progress.stage("Waiting for environment cache disk removal")
        else:
            if record.get("github_deploy_key"):
                from . import deploy_keys

                progress.stage("Revoking the worker GitHub deploy key")
                if deploy_keys.in_use(cloud, record):
                    raise RuntimeError(
                        "GitHub key retained for a running child. Retry release after it finishes."
                    )
                deploy_keys.revoke(record)
            record["status"] = "released"
            save(record)
            return {
                "name": name,
                "status": "released",
                "network": record.get("network"),
                "region": record["zone"].rsplit("-", 1)[0],
            }
        time.sleep(2)
    raise RuntimeError(f"VM or disk still present. Inspect {path}")


def regional_body(body, zones, eligible):
    """Request exactly one instance, preserving the zonal launch's properties."""
    properties = dict(body)
    name = properties.pop("name")
    properties["machineType"] = body["machineType"].rsplit("/", 1)[-1]
    properties["disks"] = [
        {
            **disk,
            "initializeParams": {
                **{
                    key: value
                    for key, value in disk["initializeParams"].items()
                    if key != "diskName"
                },
                "diskType": disk["initializeParams"]["diskType"].rsplit("/", 1)[-1],
            },
        }
        for disk in body["disks"]
    ]
    if "guestAccelerators" in body:
        properties["guestAccelerators"] = [
            {**item, "acceleratorType": item["acceleratorType"].rsplit("/", 1)[-1]}
            for item in body["guestAccelerators"]
        ]
    return {
        "count": "1",
        "minCount": "1",
        "perInstanceProperties": {name: {}},
        "instanceProperties": properties,
        "locationPolicy": {
            "locations": {
                "zones/" + zone: {"preference": "ALLOW" if zone in eligible else "DENY"}
                for zone in zones
            },
        },
    }


def regional_resources(cloud, name, zones, *, cache):
    """Check every possible zone, including any excluded by placement advice."""

    def inspect(zone):
        scope = "/zones/" + zone
        vm, disk = resources(cloud, scope, name)
        extra = cloud.call(f"{scope}/disks/{name}-1", missing=True) if cache else None
        legacy = (
            cloud.call(f"{scope}/disks/{name}-cache", missing=True) if cache else None
        )
        return zone, (vm, disk, extra, legacy)

    with ThreadPoolExecutor(max_workers=min(len(zones), 8)) as pool:
        return {zone: row for zone, row in pool.map(inspect, zones) if any(row)}


def regional_insert(cloud, req, region, candidates, record, attempt, body):
    """Return the admitted zone, or None after a definitive empty rejection."""
    eligible = {row["zone"] for row in candidates}
    zones = sorted(
        {url.rsplit("/", 1)[-1] for url in cloud.call("/regions/" + region)["zones"]}
    )
    if not eligible.issubset(zones) or any(
        z.rsplit("-", 1)[0] != region for z in zones
    ):
        raise RuntimeError("Regional zone inventory changed")
    name = record["name"]
    if regional_resources(cloud, name, zones, cache=bool(req.cache_image)):
        raise RuntimeError("Unexpected existing regional VM or disk")
    scope = "/regions/" + region
    attempt.update(scope=scope, zones=zones, eligible_zones=sorted(eligible))
    save(record)
    progress.stage(f"Creating GPU worker in {region} · provider-selected zone")
    try:
        op = cloud.call(
            f"{scope}/instances/bulkInsert?requestId={attempt['request_id']}",
            "POST",
            regional_body(body, zones, eligible),
        )
    except ApiError as exc:
        if exc.status not in (400, 403, 404):
            raise
        terminal = {"error": {"message": str(exc)}}
    else:
        attempt["operation"] = op["name"]
        save(record)
        terminal = cloud.wait(scope, op)
    present = regional_resources(cloud, name, zones, cache=bool(req.cache_image))
    if terminal.get("error"):
        if present:
            raise RuntimeError(f"Partial regional allocation for {name}. No fallback.")
        attempt.update(status="failed", error=terminal["error"])
        record["status"] = "failed"
        save(record)
        print(error_message(terminal["error"]), file=sys.stderr)
        return None
    if len(present) != 1:
        raise RuntimeError(
            f"Regional allocation for {name} is not unique. No fallback."
        )
    zone, (vm, disk, extra, legacy) = next(iter(present.items()))
    if (
        zone not in eligible
        or not vm
        or not disk
        or legacy
        or (req.cache_image and not extra)
    ):
        raise RuntimeError(
            f"Regional allocation for {name} differs from request. No fallback."
        )
    attempt["placement"] = next(row for row in candidates if row["zone"] == zone)
    record["zone"] = zone
    if req.cache_image:
        record["cache_disk_name"] = name + "-1"
    save(record)
    return zone


def admit(cloud, req, report, *, check_cancel=None, prepare=None):
    """Attempt ranked placements, retrying only verified capacity rejections."""
    lease = uuid.uuid4().hex
    if report.get("project") != cloud.project:
        raise RuntimeError("Placement belongs to a different project.")
    if not (req.build_source or req.test_image or cloud.service_account):
        raise ValueError("Configure a worker service account before provisioning.")
    prefix = f"vp-{req.kind}"
    name = f"{prefix}-{int(time.time())}-{secrets.randbits(48)}"
    record = {
        "project": cloud.project,
        "owner": owner_id(cloud),
        "name": name,
        "lease": lease,
        "attempts": [],
        "model": req.model,
        "seconds": req.seconds,
        "machine": req.machine,
        "image": req.image or IMAGES[req.kind],
        "build_source": req.build_source,
        "nat": req.nat,
    }
    if "handoff" in report:
        if (
            (req.kind != "gpu" and not (req.kind == "cpu" and report.get("submitted")))
            or req.test_image
            or req.build_source
            or not re.fullmatch(
                r"[a-zA-Z0-9][a-zA-Z0-9_.-]{0,62}", report.get("code_project", "")
            )
        ):
            raise ValueError("Regional handoff requires a GPU project")
        record["handoff"] = regional.settings(cloud, report["handoff"])
        record["handoff"]["gpu_account"] = cloud.service_account
        if report.get("submitted"):
            if req.nat != "private" or report.get("publisher_network") != "ipv6":
                raise ValueError("Submitted workers require private networking and IPv6 publication")
            record["handoff"]["submitted"] = True
        if "publisher_network" in report:
            record["handoff"]["publisher_network"] = report["publisher_network"]
    if req.test_image:
        record["test_image"] = True
    if req.cache_image:
        record.update(
            cache_image=req.cache_image,
            cache_disk_gib=req.cache_disk_gib,
            cache_image_id=cache_image_identity(cloud, req),
            cache_device="environment-cache",
        )
    # Placement refresh replaces the report, but must preserve the boot image pin.
    image_id = report.get("runtime", {}).get("image_id")
    tunnel_label = report.get("tunnel_label")
    for field in ("code_project", "branch", "revision", "repository_id", "save_key"):
        if field in report:
            record[field] = report[field]
    if req.model == "SPOT":
        record["preemption_notice_seconds"] = NOTICE_SECONDS
    tried = set()
    regional_tried = set()
    # Try available zones first. A wait budget is shared by the entire launch.
    queue_budget = req.flex_wait if req.model == "FLEX_START" else 0
    refreshes = 0
    while True:
        if check_cancel:
            check_cancel()
        candidate = next((x for x in report["ranked"] if x["zone"] not in tried), None)
        queue_seconds = 0
        if queue_budget and not candidate and tried:
            # Reuse only a zone with a definitive, verified capacity rejection.
            candidate = next((x for x in report["ranked"] if x["zone"] in tried), None)
            queue_seconds = queue_budget
        if not candidate:
            reasons = [f"{r} · {why}" for r, why in report["excluded"].items()]
            reasons.extend(error_message(item["error"]) for item in record["attempts"] if "error" in item)
            raise RuntimeError("\n".join(["No eligible placements remain.", *reasons]))
        zone = candidate["zone"]
        scope = "/zones/" + zone
        region = candidate["region"]
        if prepare:
            if req.nat != "private" or region != zone.rsplit("-", 1)[0]:
                raise ValueError("Regional runtime requires a private placement")
            prepare(zone)
            if check_cancel:
                check_cancel()
        gateway = network.ensure(cloud, region, req.nat)
        if any(resources(cloud, scope, name)):
            raise RuntimeError("Unexpected existing VM or boot disk")
        if req.cache_image and cloud.call(f"{scope}/disks/{name}-cache", missing=True):
            raise RuntimeError("Unexpected existing environment cache disk")
        if time.time() - candidate["checked_at"] >= advisor.ADVICE_TTL:
            refreshes += 1
            if refreshes > 3:
                raise RuntimeError("Capacity advice kept expiring before allocation")
            report = pricing.placement(cloud, req)
            continue
        if queue_seconds:
            print(
                f"Flex-start: waiting up to {queue_seconds}s for {zone}",
                file=sys.stderr,
            )
            queue_budget = 0
        if check_cancel:
            check_cancel()
        candidates = [
            row
            for row in report["ranked"]
            if row["region"] == region
            and row["zone"] not in tried
            and time.time() - row["checked_at"] < advisor.ADVICE_TTL
        ]
        # A healthy Spot forecast has a ranked zone and a cheaper single insert.
        # Use regional admission for unranked Standard capacity or after a
        # verified Spot stockout, when one provider request can avoid more retries.
        bulk = (
            req.kind == "gpu"
            and "handoff" not in record
            and req.model != "FLEX_START"
            and (req.model == "STANDARD" or bool(tried))
            and req.prefer_ready_network
            and region not in regional_tried
            and len(candidates) > 1
        )
        if not bulk:
            tried.add(zone)
        attempt = {
            "placement": candidate,
            "network": gateway,
            "queue_seconds": queue_seconds,
            "request_id": str(uuid.uuid4()),
            "status": "requesting",
        }
        record["attempts"].append(attempt)
        record.update(zone=zone, status="requesting", network=gateway)
        if "handoff" in record:
            regional.plan(record, zone)
            if record["handoff"].get("submitted"):
                regional._publisher_firewall(cloud, record["handoff"])
            if cloud.call(f"{scope}/disks/{name}-work", missing=True):
                raise RuntimeError("Unexpected existing workspace disk")
        save(record)
        body = insert_body(
            req,
            name,
            lease,
            zone,
            gateway["subnet"],
            service_account=cloud.service_account,
            owner=record["owner"],
            repository_id=record.get("repository_id"),
            tunnel_label=tunnel_label,
            queue_seconds=queue_seconds,
        )
        if "handoff" in record:
            body["disks"].append(regional.attachment(record, initialize=True))
        if record.get("save_key"):
            body["labels"]["vp-save-key"] = record["save_key"]
        if bulk:
            regional_tried.add(region)
            selected = regional_insert(
                cloud, req, region, candidates, record, attempt, body
            )
            if selected is None:
                continue
            zone = selected
            scope = "/zones/" + zone
            terminal = {}
        else:
            progress.stage(f"Creating {_vm_label(record)} in {zone}")
            op = cloud.call(
                f"{scope}/instances?requestId={attempt['request_id']}", "POST", body
            )
            attempt["operation"] = op["name"]
            save(record)
            terminal = cloud.wait(scope, op, queue_seconds=queue_seconds)
        if terminal.get("error"):
            attempt.update(status="failed", error=terminal["error"])
            record["status"] = "failed"
            save(record)
            errors = terminal["error"].get("errors", [])
            if not errors or not all(
                "RESOURCE_POOL_EXHAUSTED" in item.get("code", "") for item in errors
            ):
                raise RuntimeError(error_message(terminal["error"]))
            if any(resources(cloud, scope, name)):
                raise RuntimeError(f"Partial allocation for {name}. No fallback.")
            if req.cache_image and cloud.call(
                f"{scope}/disks/{name}-cache", missing=True
            ):
                raise RuntimeError(f"Partial cache allocation for {name}. No fallback.")
            if "handoff" in record and cloud.call(
                f"{scope}/disks/{name}-work", missing=True
            ):
                raise RuntimeError(
                    f"Partial workspace allocation for {name}. No fallback."
                )
            if queue_seconds:
                raise RuntimeError(error_message(terminal["error"]))
            print(error_message(terminal["error"]), file=sys.stderr)
            continue
        progress.stage(f"Verifying {_vm_label(record)} and boot disk in {zone}")
        vm, disk = resources(cloud, scope, name)
        if not vm:
            raise RuntimeError("VM disappeared during allocation")
        if not disk:
            raise RuntimeError("Boot disk disappeared during allocation")
        record.update(id=vm["id"], disk_id=disk["id"])
        if "handoff" in record:
            regional.disk_info(cloud, record, capture=True)
            save(record)
        verify(record, vm, disk, project=cloud.project, owner=record["owner"])
        if req.build_source:
            record["target_id"] = cloud.call(f"{scope}/disks/{name}-target")["id"]
        if req.cache_image:
            disk_name = cache_disk_name(record)
            cache = cloud.call(f"{scope}/disks/{disk_name}", missing=True)
            if not isinstance(cache, dict) or not matches_resource(
                cache, disk_name, cache.get("id")
            ):
                raise RuntimeError("Environment cache disk identity unavailable")
            record["cache_disk_id"] = cache["id"]
        record["status"] = "allocated"
        attempt["status"] = "allocated"
        save(record)
        try:
            verify_cache_disk(cloud, record, origin=True)
            if "handoff" in record:
                regional.verify_gpu(cloud, record, vm)
            if (
                vm["scheduling"].get("instanceTerminationAction") != "DELETE"
                or vm["scheduling"]["provisioningModel"] != req.model
                or int(vm["scheduling"]["maxRunDuration"]["seconds"]) != req.seconds
                or (
                    req.model == "SPOT"
                    and int(
                        vm["scheduling"]
                        .get("preemptionNoticeDuration", {})
                        .get("seconds", 0)
                    )
                    != NOTICE_SECONDS
                )
                or vm["networkInterfaces"][0].get("accessConfigs")
                or vm["networkInterfaces"][0]["subnetwork"] != gateway["subnet"]
                or vm["machineType"].rsplit("/", 1)[-1] != req.machine
                or (
                    req.image
                    and "/family/" not in req.image
                    and _image_path(disk.get("sourceImage", "")) != _image_path(req.image)
                )
                or (image_id is not None and disk.get("sourceImageId") != image_id)
            ):
                raise RuntimeError("Granted instance differs from request")
            accelerators = [
                {"type": a["acceleratorType"].rsplit("/", 1)[-1], "count": a["acceleratorCount"]}
                for a in vm.get("guestAccelerators", [])
            ]
            if req.accelerator and {"type": req.accelerator, "count": req.accelerator_count} not in accelerators:
                raise RuntimeError("Granted accelerator differs from request")
            if accelerators:
                record["accelerators"] = accelerators
            record["boot"] = timestamp(vm["lastStartTimestamp"])
            record["boot_budget"] = req.seconds
            record["deadline"] = deadline(vm)
            # Recheck in case a previous gateway retired while this VM was starting.
            record["network"] = network.ensure(cloud, region, req.nat)
            if "handoff" in record:
                regional.provision(cloud, record)
            save(record)
        except Exception:
            release(cloud, name)
            raise
        return record
