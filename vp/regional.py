"""Provision a private regional workspace and transfer its one writable attachment."""

import fcntl
import hashlib
import json
import os
import re
import shlex
import stat
import subprocess
import sys
import tempfile
import time
import tomllib
import uuid
from pathlib import Path
from urllib.parse import urlencode

from . import handoff, network
from .cloud import TROUBLESHOOT, ApiError, error_message
from .ownership import attribute

DEVICE = "vp-workspace"
PUBLISHER_NETWORK = "external-ipv4"
DEFAULT_VPC = "/global/networks/default"
MAX_CPU_RETRIES = 8
MAX_UNSCHEDULED_RETRIES = 3
MAX_RETRY_WAIT = 24 * 3600
SCRIPT = Path(__file__).with_name("scripts") / "continuation.sh"
FIELDS = {
    "service_account",
    "disk_gib",
    "repository",
    "token_secret",
    "image",
    "image_id",
}


def _outside_checkout(path):
    if path.resolve() != path or any(
        os.path.lexists(p / ".git") for p in (path, *path.parents)
    ):
        raise ValueError("Keep --handoff settings outside checkouts and symlinks")


def _private_json(path):
    _outside_checkout(path)
    with os.fdopen(
        os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    ) as stream:
        info = os.fstat(stream.fileno())
        if (
            not stat.S_ISREG(info.st_mode)
            or info.st_uid != os.getuid()
            or info.st_mode & 0o077
            or info.st_nlink != 1
            or info.st_size > 16384
        ):
            raise ValueError(
                "--handoff requires a private, user-owned JSON file (chmod 600)"
            )

        def unique(pairs):
            if len(pairs) != len(dict(pairs)):
                raise ValueError("Duplicate regional handoff setting")
            return dict(pairs)

        return json.load(stream, object_pairs_hook=unique)


def load(cloud, path):
    """Recheck the selected private file and image on every launch and plan."""
    if cloud.account == cloud.service_account:
        raise ValueError("Regional handoff requires a trusted launcher")
    options = _private_json(Path(path).expanduser().absolute())
    return settings(cloud, options, check_access=False)


def defaults_root():
    return Path.home() / ".config/vp/handoffs"


def _scope(identity):
    if not identity.account or not identity.project:
        raise ValueError("Select a Google account and project first.")
    if identity.account.lower() == identity.service_account.lower():
        raise ValueError("Regional handoff requires a trusted launcher")
    key = json.dumps([identity.account.lower(), identity.project]).encode()
    directory = defaults_root() / hashlib.sha256(key).hexdigest()
    _outside_checkout(directory)
    return directory


def _repository(value):
    from .git_access import _github_slug

    slug = _github_slug(value) or _github_slug("https://github.com/" + value)
    if not slug:
        raise ValueError("Expected a GitHub OWNER/REPO or GitHub URL")
    return slug.lower()


def _binding(directory, slug):
    # Neither GitHub component can contain a plus sign.
    return directory / (slug.replace("/", "+") + ".json")


def _reference(path):
    value = _private_json(path)
    if not isinstance(value, str) or not Path(value).is_absolute():
        raise ValueError("Invalid handoff settings path")
    return Path(value)


def manage(identity, args):
    """Manage launcher-only references without contacting cloud services."""
    directory = _scope(identity)
    if args.action == "show":
        entries = {}
        if directory.exists():
            for path in sorted(directory.iterdir()):
                if path.suffix == ".json":
                    slug = _repository(path.stem.replace("+", "/"))
                    entries[slug] = str(_reference(path))
    else:
        slug = _repository(args.repo)
        path = _binding(directory, slug)
        if args.action == "remove":
            path.unlink(missing_ok=True)
            entries = {}
        else:
            source = args.file.expanduser().absolute()
            _validate_settings(identity, _private_json(source))
            directory.mkdir(mode=0o700, parents=True, exist_ok=True)
            with tempfile.TemporaryDirectory(dir=directory) as temporary:
                pending = Path(temporary) / "binding"
                pending.write_text(json.dumps(str(source)))
                pending.chmod(0o600)
                pending.replace(path)
            entries = {slug: str(source)}
    if args.json:
        result = {
            "account": identity.account,
            "project": identity.project,
            "defaults": entries,
        }
        print(json.dumps(result, indent=2))
    else:
        print(f"{identity.account} · {identity.project}")
        if args.action == "remove":
            print(f"Removed handoff default for {slug}")
        elif not entries:
            print("No handoff defaults configured.")
        for name, filename in entries.items():
            print(f"{name}  {filename}")


def default_file(identity, origin):
    """Use only the frozen source's GitHub owner and repository, never its basename."""
    from .git_access import _github_slug

    slug = _github_slug(origin)
    if (
        not slug
        or not identity.account
        or not identity.project
        or identity.account == identity.service_account
    ):
        return None
    path = _binding(_scope(identity), slug.lower())
    try:
        path.lstat()
    except FileNotFoundError:
        return None
    return _reference(path)


def check_project(source):
    """Require the committed GCS configuration that Viper can bind to staging."""
    from .environment import viper_settings

    if source and source.viper_manifest:
        bucket, _, destination = viper_settings(
            tomllib.loads(source.viper_manifest.decode())
        )
        if bucket and destination != "local":
            return
    raise ValueError("--handoff requires a committed VIPER GCS workspace")


def check_isolation(cloud, stage):
    """Check the actual principals without fetching or impersonating credentials."""
    gpu = cloud.service_account
    cpu = stage["service_account"]
    if (
        not gpu
        or ("bucket" in stage and gpu != stage.get("gpu_account"))
        or cloud.account.lower() in (gpu.lower(), cpu.lower())
        or gpu.lower() == cpu.lower()
    ):
        raise ValueError("Expected separate launcher, GPU and regional CPU identities")

    from . import project

    number = project.project_number(cloud)
    secret_path = stage["token_secret"].rsplit("/versions/", 1)[0]
    if secret_path.split("/")[1] not in (cloud.project, number):
        raise ValueError(
            "Cannot verify regional isolation for another project's secret"
        )
    secret_id = secret_path.split("/")[-1]
    secret = f"//secretmanager.googleapis.com/projects/{number}/secrets/{secret_id}"
    account = f"//iam.googleapis.com/projects/{number}/serviceAccounts/{cpu}"
    project_name = f"//cloudresourcemanager.googleapis.com/projects/{cloud.project}"

    def verified_allow(explanation, resource, principal):
        aggregate = explanation.get("allowAccessState")
        if principal == cpu:
            return aggregate == "ALLOW_ACCESS_STATE_GRANTED"
        if aggregate not in (
            "ALLOW_ACCESS_STATE_NOT_GRANTED",
            "ALLOW_ACCESS_STATE_UNKNOWN_INFO",
        ):
            return False
        policies = explanation.get("explainedPolicies") or []
        missing = {resource, project_name}
        for policy in policies:
            name = policy.get("fullResourceName")
            state = policy.get("allowAccessState")
            if state == "ALLOW_ACCESS_STATE_NOT_GRANTED":
                missing.discard(name)
            elif name or state != "ALLOW_ACCESS_STATE_UNKNOWN_INFO":
                return False
        return not missing

    def require(principal, resource, permission, expected="CANNOT_ACCESS"):
        response = cloud.call(
            TROUBLESHOOT,
            "POST",
            {
                "accessTuple": {
                    "principal": principal,
                    "fullResourceName": resource,
                    "permission": permission,
                }
            },
        )
        overall = response.get("overallAccessState")
        if overall == expected:
            return
        # A known deny takes precedence over an allow. If the organization
        # is hidden, the CPU must still read the pinned version itself.
        deny = response.get("denyPolicyExplanation") or {}
        if principal == cpu and deny.get("denyAccessState") not in (
            None, "DENY_ACCESS_STATE_NOT_DENIED", "DENY_ACCESS_STATE_UNKNOWN_INFO"
        ):
            raise ValueError("Cannot verify regional isolation for CPU secret access")
        if overall == "UNKNOWN_INFO" and verified_allow(
            response.get("allowPolicyExplanation") or {},
            resource,
            principal,
        ):
            return
        raise ValueError(
            f"Cannot verify regional isolation for {principal} ({permission})"
        )

    require(gpu, project_name, "resourcemanager.projects.setIamPolicy")
    require(gpu, secret, "secretmanager.versions.access")
    require(gpu, secret, "secretmanager.secrets.setIamPolicy")
    for permission in (
        "actAs",
        "getAccessToken",
        "signBlob",
        "signJwt",
        "setIamPolicy",
    ):
        require(gpu, account, "iam.serviceAccounts." + permission)
    require(gpu, account, "iam.serviceAccountKeys.create")
    require(cpu, secret, "secretmanager.versions.access", "CAN_ACCESS")


def _publisher_account(cloud, account):
    return (
        isinstance(account, str)
        and re.fullmatch(
            r"[a-z][a-z0-9-]{4,28}[a-z0-9]@"
            + re.escape(cloud.project)
            + r"[.]iam[.]gserviceaccount[.]com",
            account,
        )
        and account != cloud.service_account.lower()
        and account != cloud.account.lower()
    )


def _validate_settings(cloud, options):
    """Accept only infrastructure settings and an explicit, nonsecret target binding."""
    if not isinstance(options, dict) or set(options) != FIELDS:
        raise ValueError("Invalid regional handoff configuration")
    account = options["service_account"]
    if (
        any(not isinstance(options[k], str) for k in FIELDS - {"disk_gib"})
        or not re.fullmatch(
            r"projects/[a-z][a-z0-9-]+/global/images/[a-z][a-z0-9-]{0,62}",
            options["image"],
        )
        or not re.fullmatch(r"[1-9][0-9]{0,19}", options["image_id"])
        or type(options["disk_gib"]) is not int
        or not 10 <= options["disk_gib"] <= 65536
        or not _publisher_account(cloud, account)
        or options["repository"].endswith((".", "-", ".git"))
        or any(part in options["repository"] for part in ("..", "--", "-/"))
        or len(options["repository"].split("/")[-1]) > 96
        or not re.fullmatch(
            r"[A-Za-z0-9_][\w-]*/[A-Za-z0-9_][\w.-]*", options["repository"], re.ASCII
        )
        or not re.fullmatch(
            r"projects/[a-z0-9-]+/secrets/[A-Za-z0-9_-]+/versions/(?:[1-9][0-9]*|latest)",
            options["token_secret"],
        )
    ):
        raise ValueError(
            "Expected a separate CPU identity, disk size, approved dataset and Secret Manager version"
        )


def settings(cloud, options, *, check_access=True):
    _validate_settings(cloud, options)
    if check_access:
        check_isolation(cloud, options)
    _check_image(cloud, options)
    return dict(options)


def _check_image(cloud, options):
    image = cloud.call("https://compute.googleapis.com/compute/v1/" + options["image"])
    if (
        image.get("id") != options["image_id"]
        or image.get("status") != "READY"
        or image.get("architecture", "X86_64") != "X86_64"
        or image.get("deprecated")
    ):
        raise ValueError("Trusted CPU image is unavailable or changed")


def _labels(record):
    return {"managed-by": "vp", "owner": record["owner"], "vp-lease": record["lease"]}


def publisher_network(cloud):
    """Check project-wide prohibitions before allocating a publisher address."""
    try:
        policy = cloud.call(
            f"https://cloudresourcemanager.googleapis.com/v1/projects/{cloud.project}"
            ":getEffectiveOrgPolicy",
            "POST",
            {"constraint": "constraints/compute.vmExternalIpAccess"},
        )
    except (ApiError, OSError):
        # Compute enforces per-instance conditions at insert even without read access.
        return PUBLISHER_NETWORK
    if policy.get("listPolicy", {}).get("allValues") == "DENY":
        return "cloud-nat"
    return PUBLISHER_NETWORK


def plan(record, zone):
    """Pin a zonal, single-writer disk to the actual GPU placement."""
    stage = record["handoff"]
    region = zone.rsplit("-", 1)[0]
    name = record["name"] + "-work"
    stage.update(
        publisher_network=stage.get("publisher_network", PUBLISHER_NETWORK),
        bucket="vp-stage-" + record["lease"],
        region=region,
        cpu_zone=zone,
        disk=name,
        scope="/zones/" + zone,
        cpu="vp-continue-" + record["lease"],
        machine="c4-standard-4"
        if record["machine"].startswith("g4-")
        else "e2-standard-2",
    )


def attachment(record, *, initialize=False):
    """Use a fresh blank disk for the GPU and only the original disk on CPU."""
    stage = record["handoff"]
    result = {
        "deviceName": DEVICE,
        "boot": False,
        "autoDelete": False,
        "mode": "READ_WRITE",
    }
    if initialize:
        kind = (
            "hyperdisk-balanced"
            if record["machine"].startswith("g4-")
            else "pd-balanced"
        )
        result["initializeParams"] = {
            "diskName": stage["disk"],
            "diskSizeGb": str(stage["disk_gib"]),
            "diskType": f"zones/{record['zone']}/diskTypes/{kind}",
            "labels": _labels(record),
        }
    else:
        result["source"] = stage["source"]
    return result


def check_attachment(stage, disk):
    """Reject boot, disposable, read-only or substituted workspace attachments."""
    if (
        disk.get("boot", False) is not False
        or disk.get("autoDelete") is not False
        or disk.get("source") != stage["source"]
        or disk.get("deviceName") != DEVICE
        or disk.get("mode", "READ_WRITE") != "READ_WRITE"
    ):
        raise RuntimeError("Regional workspace attachment changed")


def _resource(record, path):
    return "projects/" + record["project"] + path


def _canonical(link):
    return re.sub(
        r"^https://(?:www[.]googleapis[.]com|compute[.]googleapis[.]com)/compute/v1/",
        "",
        link,
    )


def check_placement(stage, disk, gpu_zone):
    """A regional volume can serve only a recorded replica in the same region."""
    region = gpu_zone.rsplit("-", 1)[0]
    cpu_zone = stage["cpu_zone"]
    if stage["region"] != region or cpu_zone.rsplit("-", 1)[0] != region:
        raise RuntimeError("Incompatible CPU region")
    if stage["scope"] == "/zones/" + gpu_zone:
        if (
            cpu_zone == gpu_zone
            and disk.get("zone", "").split("/")[-1] == gpu_zone
            and not disk.get("region")
        ):
            return
    elif stage["scope"] == "/regions/" + region:
        replicas = {z.rsplit("/", 1)[-1] for z in disk.get("replicaZones", [])}
        if (
            disk.get("region", "").split("/")[-1] == region
            and {gpu_zone, cpu_zone} <= replicas
            and not disk.get("zone")
        ):
            return
    raise RuntimeError("Incompatible workspace disk placement")


def disk_info(cloud, record, *, capture=False):
    """Check provider identity and ownership before every attachment transition."""
    from .leases import matches_resource

    stage = record["handoff"]
    path = stage["scope"] + "/disks/" + stage["disk"]
    disk = cloud.call(path)
    check_placement(stage, disk, record["zone"])
    ident = disk.get("id") if capture else stage["disk_id"]
    if (
        not matches_resource(disk, record["name"] + "-work", ident)
        or ident in (record["disk_id"], record.get("cache_disk_id"))
        or _canonical(disk["selfLink"]) != _resource(record, path)
        or not _labels(record).items() <= disk.get("labels", {}).items()
        or str(disk["sizeGb"]) != str(stage["disk_gib"])
        or disk.get("accessMode", "READ_WRITE_SINGLE") != "READ_WRITE_SINGLE"
        or disk.get("multiWriter", False)
        or (not capture and disk["selfLink"] != stage["source"])
        or (
            capture
            and any(
                disk.get(k) for k in ("sourceImage", "sourceSnapshot", "sourceDisk")
            )
        )
    ):
        raise RuntimeError("Regional workspace disk identity changed")
    if capture:
        stage.update(source=disk["selfLink"], disk_id=ident)
    return disk


def _instance(record, *, cpu=False):
    if cpu:
        stage = record["handoff"]
        return f"/zones/{stage['cpu_zone']}/instances/{stage['cpu']}"
    return f"/zones/{record['zone']}/instances/{record['name']}"


def _users(disk):
    return [_canonical(user) for user in disk.get("users", [])]


def verify_gpu(cloud, record, vm):
    """Require a single attached GPU writer before any save or detach."""
    stage = record["handoff"]
    if not stage.get("gpu_account") or [
        sa.get("email") for sa in vm.get("serviceAccounts", [])
    ] != [stage["gpu_account"]]:
        raise RuntimeError("GPU service account changed")
    disk = disk_info(cloud, record)
    if _users(disk) != [_resource(record, _instance(record))]:
        raise RuntimeError("Expected the GPU as the only workspace writer")
    check_attachment(stage, vm["disks"][-1])


def empty_receipt(bucket):
    """Keep an empty workspace distinct from an admitted publication operation."""
    return f"VIPER empty workspace verified for {bucket}"


def verify_bucket(cloud, record, *, empty=False):
    """Check project, exact location, creation identity and optional emptiness."""
    from . import project

    stage = record["handoff"]
    name = stage["bucket"]
    url = f"{project.STORAGE}/{name}"
    info = cloud.call(url)
    project.verify_bucket(name, info, project.project_number(cloud))
    if (
        name != "vp-stage-" + record["lease"]
        or info.get("location", "").lower() != record["zone"].rsplit("-", 1)[0]
        or info.get("locationType", "").lower() != "region"
        or not _labels(record).items() <= info.get("labels", {}).items()
        or not stage.get("created")
        or stage["created"] != info.get("timeCreated")
    ):
        raise RuntimeError("Staging bucket identity or region changed")
    if empty:
        page = cloud.call(
            url + "/o?versions=true&maxResults=1&fields=items(name),nextPageToken"
        )
        if page.get("items") or page.get("nextPageToken"):
            raise RuntimeError("Expected an empty staging bucket")


def provision(cloud, record):
    """Create one fresh bucket after successful placement, never adopt a collision."""
    from . import project
    from .leases import save

    stage = record["handoff"]
    info = cloud.call(
        f"{project.STORAGE}?project={cloud.project}",
        "POST",
        {
            "name": stage["bucket"],
            "location": stage["region"],
            "labels": _labels(record),
            "storageClass": "STANDARD",
            "softDeletePolicy": {"retentionDurationSeconds": "604800"},
            "iamConfiguration": {
                "uniformBucketLevelAccess": {"enabled": True},
                "publicAccessPrevention": "enforced",
            },
        },
    )
    stage["created"] = info["timeCreated"]
    save(record)
    verify_bucket(cloud, record, empty=True)
    url = f"{project.STORAGE}/{stage['bucket']}/iam"
    policy = cloud.call(url + "?optionsRequestedPolicyVersion=3")
    if not policy.get("etag"):
        raise RuntimeError("Missing staging IAM version")
    gpu = "serviceAccount:" + stage["gpu_account"]
    cpu = "serviceAccount:" + stage["service_account"]
    for role, members in (
        ("legacyBucketReader", [gpu, cpu]),
        ("objectCreator", [gpu]),
        ("objectViewer", [gpu]),
        ("objectUser", [cpu]),
    ):
        policy.setdefault("bindings", []).append(
            {"role": "roles/storage." + role, "members": members}
        )
    cloud.call(url, "PUT", policy)
    verify_bucket(cloud, record, empty=True)


def _unmount(cloud, record):
    from .project import ssh_route

    ssh, flags = ssh_route(cloud, record)
    cmd = (
        f'test "$(hostname -s)" = {record["name"]} && '
        'exec bash "$HOME/tools/vp/vp/scripts/regional.sh" unmount'
    )
    # A VIPER drainer may still hold a read handle just after sealing.
    # Repeat only a busy unmount. The script rechecks disk identity each time.
    for attempt in range(4):
        result = subprocess.run(
            [*ssh, "--command=" + cmd, *flags],
            timeout=120,
            stdin=subprocess.DEVNULL,
            stderr=subprocess.PIPE,
            text=True,
            check=False,
        )
        if result.returncode == 0:
            return
        if not record["handoff"].get("submitted") or "target is busy" not in result.stderr:
            result.check_returncode()
        if attempt == 3:
            raise RuntimeError(f"Workspace still busy. Retry vp release {record['name']}")
        time.sleep(10)


def transfer(cloud, record):
    """Resume an admitted transfer, including lost detach or insert responses."""
    from . import leases

    stage = record["handoff"]
    if stage.get("submitted") and not handoff.admitted(stage):
        raise RuntimeError("Missing submitted recovery evidence")
    if not re.fullmatch("[0-9a-f]{32}", stage.get("operation", "")):
        raise RuntimeError("Missing durable Viper handoff")
    verify_bucket(cloud, record)
    disk = disk_info(cloud, record)
    gpu = _instance(record)
    # Release verified access under this same lease lock before sealing.
    # The observer only resumes detached work and checks again before insertion.
    resumed = bool(stage.get("detached"))
    if not resumed:
        if not _users(disk) and not stage.get("detach_request"):
            # Spot deletion may win after the admission receipt is synced.
            # Never adopt a manual detach from a surviving GPU.
            if cloud.call(gpu, missing=True) is not None:
                raise RuntimeError("Workspace was detached outside the release")
            disk = disk_info(cloud, record)
            if _users(disk) or disk.get("status") != "READY":
                raise RuntimeError("Surviving workspace is not ready or in use")
            stage["gpu_lost_after_admission"] = True
        elif _users(disk):
            if _users(disk) != [_resource(record, gpu)]:
                raise RuntimeError("Workspace disk still in use")
            _boot_disk(cloud, record, create=True)
    if _users(disk) == [_resource(record, gpu)]:
        if stage.get("detached"):
            raise RuntimeError("Workspace reattached to GPU")
        vm, boot = leases.resources(cloud, "/zones/" + record["zone"], record["name"])
        leases.verify(record, vm, boot, project=cloud.project, owner=record["owner"])
        leases.verify_cache_disk(cloud, record)
        verify_gpu(cloud, record, vm)
        _unmount(cloud, record)
        verify_gpu(cloud, record, cloud.call(gpu))
        request = stage.setdefault("detach_request", str(uuid.uuid4()))
        leases.save(record)
        op = cloud.call(
            f"{gpu}/detachDisk?deviceName={DEVICE}&requestId={request}", "POST"
        )
        result = cloud.wait("/zones/" + record["zone"], op)
        if result.get("error"):
            stage.pop("detach_request")
            leases.save(record)
            raise RuntimeError(error_message(result["error"]))
        disk = disk_info(cloud, record)
    if not stage.get("detached"):
        if _users(disk):
            raise RuntimeError("Workspace disk still in use")
        if not stage.get("detach_request") and not stage.get(
            "gpu_lost_after_admission"
        ):
            raise RuntimeError("Missing workspace transfer evidence")
        stage["detached"] = True
        leases.save(record)
    if stage.get("submitted") and record["status"] != "released":
        return 30  # Start publication only after the compute release is confirmed.
    return _request_cpu(cloud, record, disk, resumed=resumed)


def _boot_disk(cloud, record, *, create=False):
    """Verify the actual boot volume before a credentialed VM can use it."""
    from .leases import save

    stage = record["handoff"]
    scope = "/zones/" + stage["cpu_zone"]
    path = scope + "/disks/" + stage["cpu"]
    disk = cloud.call(path, missing=True)
    if disk is None and create:
        if "boot_id" in stage:
            raise RuntimeError("Pinned continuation boot disk disappeared")
        _check_image(cloud, stage)
        request = stage.setdefault("boot_request", str(uuid.uuid4()))
        save(record)
        kind = (
            "hyperdisk-balanced"
            if stage["machine"].startswith("c4-")
            else "pd-balanced"
        )
        result = cloud.wait(
            scope,
            cloud.call(
                scope + "/disks?requestId=" + request,
                "POST",
                {
                    "name": stage["cpu"],
                    "sourceImage": stage["image"],
                    "labels": {**_labels(record), "vp-boot": request},
                    "type": scope.lstrip("/") + "/diskTypes/" + kind,
                },
            ),
        )
        if result.get("error"):
            stage.pop("boot_request")
            save(record)
            raise RuntimeError(error_message(result["error"]))
        disk = cloud.call(path)
    if (
        not disk
        or not stage.get("boot_request")
        or disk.get("labels", {}).get("vp-boot") != stage["boot_request"]
        or disk.get("status") != "READY"
        or not disk.get("id")
        or disk["id"] != stage.get("boot_id", disk["id"])
        or disk["id"]
        in (record["disk_id"], stage["disk_id"], record.get("cache_disk_id"))
        or _canonical(disk["selfLink"]) != _resource(record, path)
        or not _labels(record).items() <= disk.get("labels", {}).items()
        or disk.get("sourceImageId") != stage["image_id"]
        or _canonical(disk.get("sourceImage", "")) != stage["image"]
        or (create and (_users(disk) or disk.get("lastDetachTimestamp")))
    ):
        raise RuntimeError("Untrusted or replaced regional CPU boot disk")
    if "boot_id" not in stage:
        stage.update(boot_id=disk["id"], boot_source=disk["selfLink"])
        save(record)
    return disk


def _cpu_body(record, subnet):
    from .capacity_advisor import Request
    from .leases import insert_body

    stage = record["handoff"]
    body = insert_body(
        Request("cpu", "STANDARD", 14400, machine_type=stage["machine"]),
        stage["cpu"],
        record["lease"],
        stage["cpu_zone"],
        subnet,
        service_account=stage["service_account"],
        owner=record["owner"],
    )
    body.pop("tags", None)
    if stage.get("publisher_network") == "ipv6":
        body["networkInterfaces"][0].update(
            network=_resource(record, "/global/networks/vp-gateway"),
            stackType="IPV4_IPV6",
            ipv6AccessConfigs=[{"type": "DIRECT_IPV6", "networkTier": "PREMIUM"}],
        )
    elif "publisher_network" in stage:
        nic = body["networkInterfaces"][0]
        nic.update(network=_resource(record, DEFAULT_VPC), stackType="IPV4_ONLY")
        if _direct(stage):
            nic["accessConfigs"] = [{"name": "External NAT", "type": "ONE_TO_ONE_NAT"}]
    body["scheduling"]["instanceTerminationAction"] = "STOP"
    body["metadata"]["items"].append({"key": "block-project-ssh-keys", "value": "TRUE"})
    body["labels"].pop("vp-parent", None)
    body["labels"]["workload"] = "vp-continuation"
    body["disks"] = [
        {
            "source": stage["boot_source"],
            "boot": True,
            "autoDelete": True,
            "mode": "READ_WRITE",
        },
        attachment(record),
    ]
    values = {
        "VP_PROJECT": record["code_project"],
        "VP_OPERATION": stage["operation"],
        "VP_RETRY": stage.get("retry", ""),
        "VP_SUBMITTED": "1" if stage.get("submitted") else "0",
        "VIPER_HF_REPOSITORY": stage["repository"],
        "VIPER_HF_TOKEN_SECRET": stage["token_secret"],
        "VIPER_STAGING_BUCKET": stage["bucket"],
    }
    script = "#!/bin/bash\n" + "".join(
        f"export {k}={shlex.quote(v)}\n" for k, v in values.items()
    )
    script += SCRIPT.read_text()
    body["metadata"]["items"].extend(
        [
            {"key": "startup-script", "value": script},
            {"key": "enable-guest-attributes", "value": "TRUE"},
            {"key": "vp-workspace-id", "value": stage["disk_id"]},
            {"key": "vp-operation", "value": stage["operation"]},
        ]
    )
    return body


class RetryLimit(ValueError):
    """Stop the observer without claiming publication or removing evidence."""


def _reserve_retry(stage, *, scheduled):
    """Count distinct CPU requests, including replacements, across launcher restarts."""
    total = stage.get("cpu_retries", 0)
    unscheduled = stage.get("unscheduled_retries", 0)
    if total >= MAX_CPU_RETRIES or (
        not scheduled and unscheduled >= MAX_UNSCHEDULED_RETRIES
    ):
        raise RetryLimit(
            f"Regional CPU retry limit reached for {stage['operation']}. "
            f"Inspect the CPU log and retained disk {stage['disk']} before recovery."
        )
    stage["cpu_retries"] = total + 1
    if not scheduled:
        stage["unscheduled_retries"] = unscheduled + 1


def _retry_wait(stage):
    """Never start ahead of a saved deadline, even if guest attributes disappear."""
    delay = stage.get("retry_at", 0) - time.time()
    if delay > MAX_RETRY_WAIT:
        raise RetryLimit(
            "Regional retry exceeds 24 hours. Inspect the CPU log and retained workspace."
        )
    return min(delay, 3600) if delay > 0 else None


def _request_cpu(cloud, record, disk, *, resumed):
    """Use the original GPU lease as the retry handle. Never wait for CPU boot."""
    from .leases import save

    stage = record["handoff"]
    scope = "/zones/" + stage["cpu_zone"]
    cpu = _instance(record, cpu=True)
    if stage.get("cpu_exit") in (0, 1):
        return None
    vm = cloud.call(cpu, missing=True)
    if vm:
        if (
            not stage.get("insert_request")
            or vm["labels"].get("vp-lease") != record["lease"]
            or vm["labels"].get("vp-owner") != record["owner"]
            or vm["labels"].get("workload") != "vp-continuation"
            or hashlib.sha256(
                (attribute(vm, "startup-script") or "").encode()
            ).hexdigest()
            != stage.get("startup_hash")
            or attribute(vm, "vp-operation") != stage["operation"]
            or attribute(vm, "vp-workspace-id") != stage["disk_id"]
            or [sa.get("email") for sa in vm.get("serviceAccounts", [])]
            != [stage["service_account"]]
            or attribute(vm, "block-project-ssh-keys") != "TRUE"
            or attribute(vm, "startup-script-url") is not None
            or attribute(vm, "ssh-keys") is not None
            or attribute(vm, "enable-guest-attributes") != "TRUE"
            or len(vm["networkInterfaces"]) != 1
            or not vm.get("id")
            or vm["id"] != stage.get("cpu_id", vm["id"])
            or len(vm["disks"]) != 2
            or _users(disk) != [_resource(record, cpu)]
        ):
            raise RuntimeError("Continuation VM identity or disk owner changed")
        _check_interface(record, vm["networkInterfaces"][0])
        check_attachment(stage, vm["disks"][1])
        boot = _boot_disk(cloud, record)
        if (
            vm["disks"][0].get("source") != boot["selfLink"]
            or vm["disks"][0].get("boot") is not True
            or vm["disks"][0].get("autoDelete") is not True
            or _users(boot) != [_resource(record, cpu)]
        ):
            raise RuntimeError("Continuation CPU boot attachment changed")
        if "cpu_id" not in stage:
            stage["cpu_id"] = vm["id"]
            save(record)
        if vm["status"] == "TERMINATED":
            return _stopped(cloud, record, vm)
        if "publisher_network" in stage:
            _publisher_firewall(cloud, stage)
        return 30
    if _users(disk):
        raise RuntimeError("Unexpected workspace writer")
    if "terminal_exit" in stage:
        stage["cpu_exit"] = stage.pop("terminal_exit")
        save(record)
        return None
    if delay := _retry_wait(stage):
        return delay
    if operation := stage.get("insert_operation"):
        prior = cloud.call(scope + "/operations/" + operation, missing=True)
        if prior and prior.get("status") != "DONE":
            return 30
        target_id = str(prior["targetId"]) if prior and prior.get("targetId") else None
        if not (prior and prior.get("error")) and not (
            stage.get("cpu_id") or target_id
        ):
            raise RuntimeError("Unconfirmed CPU identity after insertion")
        if target_id and stage.get("cpu_id") and target_id != stage["cpu_id"]:
            raise RuntimeError("Continuation insertion target changed")
        if prior and _direct(stage) and "constraints/compute.vmExternalIpAccess" in str(
            prior.get("error", {})
        ):
            stage["publisher_network"] = "cloud-nat"
    if resumed:
        check_isolation(cloud, stage)
    if stage.get("insert_operation") or stage.get("cpu_id"):
        _reserve_retry(stage, scheduled=False)
        # A deleted VM normally takes its boot disk with it. Only forget the
        # pinned ID after proving absence, never on a same-name replacement.
        boot_path = scope + "/disks/" + stage["cpu"]
        boot = cloud.call(boot_path, missing=True)
        if boot is None:
            if cloud.call(cpu, missing=True) or _users(disk_info(cloud, record)):
                raise RuntimeError("Continuation reappeared during recovery")
            for key in ("boot_request", "boot_id", "boot_source"):
                stage.pop(key, None)
        else:
            _boot_disk(cloud, record, create=True)
        for key in (
            "insert_operation",
            "insert_request",
            "cpu_id",
            "restart_boot",
            "restart_request",
            "start_id",
            "startup_hash",
            "retry_at",
        ):
            stage.pop(key, None)
        save(record)
    _boot_disk(cloud, record, create=True)
    gateway = _gateway(cloud, record)
    if stage.get("gpu_lost_after_admission"):
        # Provisioning the boot disk and gateway may take minutes.
        disk = disk_info(cloud, record)
        if (
            disk.get("status") != "READY"
            or _users(disk)
            or cloud.call(_instance(record), missing=True) is not None
        ):
            raise RuntimeError("Surviving workspace changed before CPU insertion")
    body = _cpu_body(record, gateway["subnet"])
    digest = hashlib.sha256(attribute(body, "startup-script").encode()).hexdigest()
    if stage.get("insert_request") and digest != stage.get("startup_hash"):
        raise RuntimeError("Continuation startup changed during unresolved insertion")
    stage["startup_hash"] = digest
    request = stage.setdefault("insert_request", str(uuid.uuid4()))
    save(record)
    try:
        op = cloud.call(scope + "/instances?requestId=" + request, "POST", body)
    except (OSError, ApiError) as error:
        if (
            isinstance(error, ApiError)
            and error.status in (400, 403, 412)
            and "constraints/compute.vmExternalIpAccess" in str(error)
            and _direct(stage)
        ):
            # A definitive refusal has no VM. Never change the insert body
            # behind an unresolved request ID or after a transport timeout.
            stage["publisher_network"] = "cloud-nat"
            stage.pop("insert_request")
            save(record)
            print("External IP denied by organization policy. Publisher uses Cloud NAT.",
                  file=sys.stderr, flush=True)
            return _request_cpu(cloud, record, disk, resumed=True)
        if isinstance(error, ApiError) and error.status not in (
            408,
            429,
            500,
            502,
            503,
            504,
        ):
            raise
        # The insert may have succeeded. Reconcile it with this request ID
        # after GPU release, just like an asynchronous capacity failure.
        print(
            f"Regional CPU request unconfirmed. Retrying from lease. {error}",
            file=sys.stderr,
        )
        return 30
    stage["insert_operation"] = op["name"]
    if op.get("targetId"):
        stage["cpu_id"] = str(op["targetId"])
    save(record)
    if op.get("error"):
        print(error_message(op["error"]), file=sys.stderr)
    return 30


def _direct(stage):
    """Only the external IPv4 route can fall back to Cloud NAT."""
    if stage.get("publisher_network", "cloud-nat") in ("cloud-nat", "ipv6"):
        return False
    if stage["publisher_network"] != PUBLISHER_NETWORK:
        raise ValueError("Unknown continuation network")
    return True


def _publisher_subnet(record):
    return _resource(
        record, f"/regions/{record['handoff']['region']}/subnetworks/default"
    )


def _check_interface(record, nic):
    configs = nic.get("accessConfigs", [])
    stage = record["handoff"]
    if stage.get("publisher_network") == "ipv6":
        subnet = f"/regions/{stage['region']}/subnetworks/vp-gateway"
        v6 = nic.get("ipv6AccessConfigs", [])
        if (
            configs
            or nic.get("stackType") != "IPV4_IPV6"
            or _canonical(nic.get("network", "")) != _resource(record, "/global/networks/vp-gateway")
            or _canonical(nic.get("subnetwork", "")) != _resource(record, subnet)
            or len(v6) != 1
            or v6[0].get("type") != "DIRECT_IPV6"
            or v6[0].get("networkTier") != "PREMIUM"
        ):
            raise RuntimeError("Continuation IPv6 interface changed")
        return
    if nic.get("ipv6AccessConfigs") or nic.get("stackType", "IPV4_ONLY") != "IPV4_ONLY":
        raise RuntimeError("Unexpected continuation IPv6 configuration")
    if "publisher_network" in record["handoff"] and (
        _canonical(nic.get("network", "")) != _resource(record, DEFAULT_VPC)
        or _canonical(nic.get("subnetwork", "")) != _publisher_subnet(record)
    ):
        raise RuntimeError("Continuation publisher network changed")
    if not _direct(record["handoff"]):
        if configs:
            raise RuntimeError("Unexpected external IP on private continuation")
        return
    # GCE releases the ephemeral address while stopped. Verify the config, not natIP.
    if (
        len(configs) != 1
        or configs[0].get("type") != "ONE_TO_ONE_NAT"
        or configs[0].get("name") != "External NAT"
    ):
        raise RuntimeError("Continuation publisher interface changed")


def _check_policies(effective):
    """Only accept policies whose ingress rules deny or delegate to the next layer."""
    # Compute spells the repeated field firewallPolicys in its REST response.
    if (
        not isinstance(effective, dict)
        or effective.keys() - {"firewalls", "firewallPolicys"}
        or any(not isinstance(items, list) for items in effective.values())
    ):
        raise ValueError("Unrecognized effective firewall response")
    for policy in effective.get("firewallPolicys", []):
        rules = policy.get("rules") if isinstance(policy, dict) else None
        if not isinstance(rules, list) or not rules:
            raise ValueError("Missing effective firewall policy rules")
        for rule in rules:
            if not isinstance(rule, dict) or not (
                rule.get("disabled") is True
                or rule.get("direction") == "EGRESS"
                or rule.get("action") in ("deny", "goto_next")
            ):
                raise ValueError(
                    "Effective firewall policy may bypass publisher ingress deny"
                )


def _publisher_firewall(cloud, stage):
    """Inspect the isolated gateway network or enforce the default VPC deny."""
    account = stage["service_account"]
    if (
        not _publisher_account(cloud, account)
        or stage["gpu_account"] != cloud.service_account
    ):
        raise ValueError("Expected a dedicated publisher service account")
    if stage.get("publisher_network") == "ipv6":
        gateway = f"vp-gateway@{cloud.project}.iam.gserviceaccount.com"
        if gateway in (account, cloud.service_account):
            raise ValueError("Expected a separate gateway identity")
        region = stage["region"]
        vpc = "/global/networks/vp-gateway"
        network_id = f"projects/{cloud.project}{vpc}"
        path = f"/regions/{region}/subnetworks/vp-gateway"
        subnet = cloud.call(path)
        if (
            _canonical(subnet.get("selfLink", "")) != f"projects/{cloud.project}{path}"
            or _canonical(subnet.get("network", "")) != network_id
            or subnet.get("privateIpGoogleAccess") is not True
            or subnet.get("stackType") != "IPV4_IPV6"
            or subnet.get("ipv6AccessType") != "EXTERNAL"
        ):
            raise ValueError("Expected a dual-stack gateway subnet with Private Google Access")
        query = ""
        while True:
            page = cloud.call(f"/regions/{region}/routers" + query)
            if page.get("unreachables") or any(
                router.get("nats") and _canonical(router["network"]) == network_id
                for router in page.get("items", [])
            ):
                raise ValueError("Cannot verify a NAT-free gateway network")
            if not page.get("nextPageToken"):
                break
            query = "?" + urlencode({"pageToken": page["nextPageToken"]})
        query = urlencode({"network": "https://www.googleapis.com/compute/v1/" + network_id})
        for endpoint in (
            vpc + "/getEffectiveFirewalls",
            f"/regions/{region}/firewallPolicies/getEffectiveFirewalls?{query}",
        ):
            effective = cloud.call(endpoint)
            _check_policies(effective)
            for rule in effective.get("firewalls", []):
                if rule.get("disabled") is True or rule.get("direction") == "EGRESS":
                    continue
                if rule.get("allowed") and (
                    rule.get("targetServiceAccounts") != [gateway] or rule.get("targetTags")
                ):
                    raise ValueError("Gateway firewall may allow publisher ingress")
        return
    name = "vp-publisher-deny-ingress-" + account.split("@")[0]
    path = "/global/firewalls/" + name
    network_id = f"projects/{cloud.project}{DEFAULT_VPC}"
    expected = {
        "name": name,
        "direction": "INGRESS",
        "priority": 0,
        "sourceRanges": ["0.0.0.0/0"],
        "targetServiceAccounts": [account],
        "denied": [{"IPProtocol": "all"}],
    }
    rule = cloud.call(path, missing=True)
    if rule is None:
        body = dict(expected, network=network_id, disabled=False)
        result = cloud.wait("/global", cloud.call("/global/firewalls", "POST", body))
        if result.get("error"):
            raise RuntimeError(error_message(result["error"]))
        rule = cloud.call(path)

    def matches(rule):
        return not (
            not isinstance(rule, dict)
            or _canonical(rule.get("selfLink", "")) != f"projects/{cloud.project}{path}"
            or _canonical(rule.get("network", "")) != network_id
            or rule.get("disabled", False) is not False
            or type(rule.get("priority")) is not int
            or any(rule.get(key) != value for key, value in expected.items())
            or any(
                rule.get(key)
                for key in (
                    "allowed",
                    "sourceTags",
                    "targetTags",
                    "sourceServiceAccounts",
                    "destinationRanges",
                )
            )
        )

    if not matches(rule):
        raise ValueError(f"Conflicting publisher firewall rule {name}")

    effective = cloud.call(DEFAULT_VPC + "/getEffectiveFirewalls")
    _check_policies(effective)
    if not any(
        matches(item) and item.get("id") == rule.get("id")
        for item in effective.get("firewalls", [])
    ):
        raise ValueError(f"Publisher firewall rule {name} is not effective")
    query = urlencode(
        {"network": "https://www.googleapis.com/compute/v1/" + network_id}
    )
    _check_policies(
        cloud.call(
            f"/regions/{stage['region']}/firewallPolicies/getEffectiveFirewalls?{query}"
        )
    )


def _gateway(cloud, record):
    stage = record["handoff"]
    if stage.get("publisher_network") == "ipv6":
        _publisher_firewall(cloud, stage)
        path = f"/regions/{stage['region']}/subnetworks/vp-gateway"
        return {"subnet": _resource(record, path)}
    if "publisher_network" in stage:
        direct = _direct(stage)
        path = f"/regions/{stage['region']}/subnetworks/default"
        subnet = cloud.call(path)
        if _canonical(subnet.get("selfLink", "")) != _publisher_subnet(
            record
        ) or _canonical(subnet.get("network", "")) != _resource(record, DEFAULT_VPC):
            raise ValueError("Publisher subnet is outside the expected default VPC")
        _publisher_firewall(cloud, stage)
        if direct:
            return {"subnet": _publisher_subnet(record)}
    # Private Google Access alone cannot reach the Hub.
    policy = "existing" if record["nat"] == "existing" else "ephemeral"
    return network.ensure(cloud, record["handoff"]["region"], policy)


def _publication_receipt(stage, lines):
    """Accept only the trusted continuation's complete, operation-bound report."""
    if len(lines) != 2:
        return None
    try:
        receipt = json.loads(lines[1])
    except (ValueError, RecursionError):
        return None
    if not handoff.valid_receipt(stage, receipt) or json.dumps(receipt, sort_keys=True) != lines[1]:
        return None
    return receipt


def _stopped(cloud, record, vm):
    """Release a finished CPU or wait off-compute until Viper's next attempt."""
    from .leases import save

    stage = record["handoff"]
    cpu = _instance(record, cpu=True)
    attrs = cloud.call(cpu + "/getGuestAttributes?queryPath=vp/exit", missing=True)
    attrs = attrs or {}
    values = [
        v["value"]
        for v in attrs.get("queryValue", {}).get("items", [])
        if v["namespace"] == "vp" and v["key"] == "exit"
    ]
    lines = (
        attrs.get("variableValue") or (values[0] if len(values) == 1 else "")
    ).splitlines()
    code = lines[0] if lines else ""
    if "terminal_exit" in stage:
        code = str(stage["terminal_exit"])
    elif code == "0" and stage.get("submitted"):
        receipt = _publication_receipt(stage, lines)
        if receipt is None:
            print(
                "Missing publication receipt. Retrying VIPER verification.", flush=True
            )
            code = ""
        else:
            stage["receipt"] = receipt
    if code in ("0", "1"):
        # Stop only this bounded VM. The workspace is never a deletion target.
        stage["terminal_exit"] = int(code)
        save(record)
        print(*lines[1:], sep="\n", flush=True)
        result = cloud.wait("/zones/" + stage["cpu_zone"], cloud.call(cpu, "DELETE"))
        if result.get("error"):
            raise RuntimeError(error_message(result["error"]))
        stage["cpu_exit"] = stage.pop("terminal_exit")
        save(record)
        return None
    if code == "75" and lines[1:]:
        print(*lines[1:], sep="\n", flush=True)
    scheduled = code == "75" and bool(
        re.fullmatch(r"Retry after [0-9]{1,12}(?:[.][0-9]+)?", lines[-1])
    )
    if scheduled:
        retry_at = float(lines[-1].split()[-1])
        if stage.get("retry_at") != retry_at:
            stage["retry_at"] = retry_at
            save(record)
    # Guest attributes may disappear while the CPU remains stopped.
    if delay := _retry_wait(stage):
        return delay
    if stage.get("restart_boot") == vm.get("lastStartTimestamp") and stage.get(
        "restart_request"
    ):
        op = cloud.call(
            f"/zones/{stage['cpu_zone']}/operations/" + stage["restart_request"],
            missing=True,
        )
        if op and not op.get("error"):
            return 30
    # If a response was lost but the guest ran, the next stopped boot needs
    # its own request ID. Reuse the ID only while reconciling the same boot.
    if stage.get("restart_boot") != vm.get("lastStartTimestamp"):
        stage.pop("start_id", None)
    stage["restart_boot"] = vm.get("lastStartTimestamp")
    stage.pop("restart_request", None)
    if "start_id" not in stage:
        _reserve_retry(stage, scheduled=scheduled)
        stage["start_id"] = str(uuid.uuid4())
    request = stage["start_id"]
    check_isolation(cloud, stage)
    _gateway(cloud, record)
    save(record)
    op = cloud.call(cpu + "/start?requestId=" + request, "POST")
    stage.pop("start_id")
    stage["restart_request"] = op["name"]
    save(record)
    return 30


def supervise(cloud, record):
    """Detach an infrastructure observer. The existing lease survives client loss."""
    from .leases import path_for

    if record["handoff"].get("cpu_exit") in (0, 1):
        return
    log = path_for(record["name"], record["owner"]).with_suffix(".cpu.log")
    with os.fdopen(
        os.open(log, os.O_APPEND | os.O_CREAT | os.O_WRONLY | os.O_NOFOLLOW, 0o600), "a"
    ) as out:
        subprocess.Popen(
            [
                sys.executable,
                "-u",
                "-m",
                "vp.regional",
                record["name"],
                cloud.project,
                cloud.account,
                cloud.service_account,
                cloud.settings.workflow_region,
            ],
            cwd=Path(__file__).resolve().parents[1],
            stdin=subprocess.DEVNULL,
            stdout=out,
            stderr=subprocess.STDOUT,
            start_new_session=True,
        )
    print(f"Regional CPU requested · {record['handoff']['cpu']} · {log}", flush=True)


def _observe(name, project, account, service, workflow_region):
    """Retry only infrastructure; the regional Viper entrypoint owns all work."""
    from . import config, leases
    from .cloud import Cloud
    from .ownership import owner_id

    cloud = Cloud(
        config.Settings(
            project=project,
            account=account,
            service_account=service,
            workflow_region=workflow_region,
        )
    )
    owner = owner_id(cloud)
    path = leases.path_for(name, owner)
    with path.with_suffix(".cpu.lock").open("a") as observer:
        try:
            fcntl.flock(observer, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return
        for _ in range(480):
            time.sleep(30)
            with path.with_suffix(".lock").open("a") as lock:
                fcntl.flock(lock, fcntl.LOCK_EX)
                record = json.loads(path.read_text())
                leases.check_lease(record, name, project=project, owner=owner)
                if not record["handoff"].get("detached"):
                    raise RuntimeError("Unconfirmed workspace transfer")
                try:
                    interval = transfer(cloud, record)
                except RetryLimit as exc:
                    print(exc, flush=True)
                    return
                except (ValueError, subprocess.SubprocessError) as exc:
                    print(f"{exc}\nRetry with vp release {name}", flush=True)
                    return
                except (OSError, RuntimeError) as exc:
                    print(exc, flush=True)
                    continue
            if interval is None:
                return
            if interval > 30:
                time.sleep(interval - 30)
        print(f"Retry with vp release {name}", flush=True)


if __name__ == "__main__":
    _observe(*sys.argv[1:])
