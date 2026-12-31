"""Verify private storage, connect to workers and inventory managed CPU images."""

import re
import subprocess
import tempfile
import time
from contextlib import contextmanager, suppress
from pathlib import Path
from urllib.parse import urlencode

from . import metadata, progress
from .cloud import ApiError
from .environment import valid_bucket_name

SCRIPTS = Path(__file__).resolve().with_name("scripts")
STORAGE = "https://storage.googleapis.com/storage/v1/b"
RECOVERY_PERMISSIONS = (
    "storage.buckets.get",
    "storage.objects.get",
    "storage.objects.create",
    "storage.objects.list",
)
MANIFESTS = ("pyproject.toml", "uv.lock", ".python-version")
SLUG = r"[a-z][a-z0-9-]{0,27}"
IMAGE_NAME = re.compile(rf"(?P<family>vp-(?P<slug>{SLUG})-cpu)-[0-9a-f]{{16}}")


class ProjectIdentityError(RuntimeError):
    """The selected project's number could not be established."""


def project_number(cloud):
    """Use verified VM identity on workers and Resource Manager elsewhere."""
    worker = cloud.service_account and cloud.account == cloud.service_account
    try:
        if worker:
            return metadata.worker_project_number(cloud)
        info = cloud.call(
            f"https://cloudresourcemanager.googleapis.com/v1/projects/{cloud.project}"
        )
        number = str(info["projectNumber"])
        if not number.isascii() or not number.isdecimal():
            raise ValueError("Invalid project number")
        return number
    except (OSError, RuntimeError, KeyError, TypeError, ValueError) as error:
        source = "VM metadata" if worker else "Cloud Resource Manager"
        raise ProjectIdentityError(
            f"Could not verify project {cloud.project} through {source}. {error}"
        ) from error


def bucket(cloud, name, *, labels=None):
    """Create a missing private VIPER bucket and verify its ownership and policy."""
    if not valid_bucket_name(name):
        raise ValueError("Expected a GCS bucket name in viper.toml")
    owner = project_number(cloud)
    url = f"{STORAGE}/{name}"
    info = cloud.call(url, missing=True)
    if info is None:
        try:
            cloud.call(
                f"{STORAGE}?project={cloud.project}",
                "POST",
                {
                    "name": name,
                    "location": "US",
                    **({"labels": labels} if labels else {}),
                    "storageClass": "STANDARD",
                    "iamConfiguration": {
                        "uniformBucketLevelAccess": {"enabled": True},
                        "publicAccessPrevention": "enforced",
                    },
                    "softDeletePolicy": {"retentionDurationSeconds": "604800"},
                },
            )
        except ApiError as error:
            if error.status != 409:
                raise
        info = cloud.call(url)
    verify_bucket(name, info, owner)
    return info


def missing_permissions(cloud, url):
    """Check effective recovery permissions for the attached worker."""
    query = urlencode({"permissions": RECOVERY_PERMISSIONS}, doseq=True)
    granted = cloud.call(f"{url}/iam/testPermissions?{query}")
    return sorted(set(RECOVERY_PERMISSIONS) - set(granted.get("permissions", [])))


def check_recovery_bucket(cloud, name, *, worker=False):
    """Check the committed destination before provisioning and again on the VM."""
    if not valid_bucket_name(name):
        raise ValueError("Invalid bucket in viper.toml")
    url = f"{STORAGE}/{name}"
    try:
        info = cloud.call(url)
    except ApiError as error:
        if error.status not in (403, 404):
            raise
        raise RuntimeError(
            f"{cloud.account} cannot verify gs://{name} (HTTP {error.status}). "
            f"Select the bucket's project or commit a viper.toml destination "
            f"owned by {cloud.project}."
        ) from error
    owner = metadata.worker_project_number(cloud) if worker else project_number(cloud)
    verify_bucket(name, info, owner)
    if worker and (missing := missing_permissions(cloud, url)):
        raise RuntimeError(f"Worker lacks {', '.join(missing)} on gs://{name}")


def verify_bucket(name, info, owner):
    """Reject foreign buckets and destinations without enforced public access prevention."""
    policy = info.get("iamConfiguration", {})
    if (
        not valid_bucket_name(name)
        or not owner
        or str(info.get("projectNumber")) != str(owner)
        or info.get("name") != name
        or not policy.get("uniformBucketLevelAccess", {}).get("enabled")
        or policy.get("publicAccessPrevention") != "enforced"
    ):
        raise ValueError(
            f"Unsafe or foreign bucket gs://{name}. Check ownership and access settings."
        )


def ssh_route(cloud, vm):
    """Build the IAP route for the resolved account, project and VM."""
    ssh = [
        "gcloud",
        "compute",
        "ssh",
        vm["name"],
        "--quiet",
        "--tunnel-through-iap",
        f"--project={cloud.project}",
        f"--account={cloud.account}",
        f"--zone={vm['zone']}",
    ]
    flags = ["--", "-a", "-T", "-o", "BatchMode=yes", "-o", "ConnectTimeout=20"]
    return ssh, flags


@contextmanager
def multiplex():
    """Keep the authenticated SSH transport private to one launch."""
    with tempfile.TemporaryDirectory(prefix="dg-", dir="/tmp") as directory:
        path = str(Path(directory) / "ssh")
        try:
            yield path
        finally:
            if Path(path).exists():
                with suppress(OSError, subprocess.TimeoutExpired):
                    subprocess.run(
                        ["ssh", "-S", path, "-O", "exit", "localhost"],
                        capture_output=True,
                        check=False,
                        timeout=5,
                    )


def connection(cloud, vm, *, control_path=None):
    """Wait for IAP SSH readiness and return the worker command components."""
    ssh, flags = ssh_route(cloud, vm)
    if control_path is not None:
        flags.extend(
            [
                "-o",
                "ControlMaster=auto",
                "-o",
                "ControlPersist=60",
                "-o",
                f"ControlPath={control_path}",
            ]
        )
    progress.stage("Waiting for SSH through IAP")
    # Allow IAP proxy startup to finish even on a busy launch computer.
    # Retain a generous retry window and use the original route for real work.
    probe_flags = [
        "ConnectTimeout=15" if flag == "ConnectTimeout=20" else flag for flag in flags
    ]
    deadline = time.monotonic() + 240
    for attempt in range(1, 31):
        progress.detail(f"attempt {attempt}/30")
        test = subprocess.run(
            [*ssh, "--command=true", *probe_flags],
            check=False,
            capture_output=True,
            timeout=60,
        )
        if not test.returncode:
            break
        if any(
            m in test.stderr
            for m in (
                b"Required 'compute.",
                b"PERMISSION_DENIED",
                b"Reauthentication failed",
                b"cannot prompt during non-interactive execution",
            )
        ):
            raise RuntimeError(test.stderr.decode(errors="replace")[-800:])
        if b"4033" in test.stderr:
            raise RuntimeError(
                f"IAP denied SSH for {cloud.account} in {cloud.project}."
            )
        if time.monotonic() >= deadline:
            raise TimeoutError("IAP SSH did not become ready within 240 seconds")
        time.sleep(1)
    else:
        raise RuntimeError(test.stderr.decode(errors="replace")[-800:])
    return vm, ssh, flags


def managed(image):
    """Check ownership and ensure the managed image name agrees with its family."""
    name = IMAGE_NAME.fullmatch(image.get("name", ""))
    return bool(
        name
        and image.get("family") == name["family"]
        and image.get("labels", {}).get("managed-by") == "vp"
    )


def matches(image, family=None):
    """Check that an image belongs to the expected managed family and is usable."""
    return (
        image is not None
        and managed(image)
        and (family is None or image.get("family") == family)
        and image.get("status") == "READY"
        and image.get("architecture", "X86_64") == "X86_64"
        and not image.get("deprecated")
    )


def inventory(cloud):
    """Read all managed images in the active project, newest first."""
    params = {
        "fields": "nextPageToken,items(id,name,family,labels,status,architecture,deprecated,creationTimestamp,diskSizeGb,selfLink)"
    }
    images = []
    while True:
        page = cloud.call("/global/images?" + urlencode(params))
        images.extend(i for i in page.get("items", []) if managed(i))
        if not page.get("nextPageToken"):
            return sorted(images, key=lambda i: i["creationTimestamp"], reverse=True)
        params["pageToken"] = page["nextPageToken"]
