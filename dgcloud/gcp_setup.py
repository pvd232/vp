"""Inspect project prerequisites and prepare worker access during administrator setup."""

import re
import subprocess
import time

from . import network
from .capacity_advisor import diagnostic_regions
from .cloud import ApiError

INVENTORY_ROLE = "allocateWorkerInventory"
INVENTORY_PERMISSION = "compute.instances.list"
PLANNING_ROLE = "allocateWorkerPlanning"
PLANNING_PERMISSIONS = (
    "compute.advice.capacity",
    "compute.machineTypes.get",
    "compute.projects.get",
    "compute.regions.get",
    "compute.regions.list",
    "compute.routers.list",
    "compute.subnetworks.get",
)

SERVICES = (
    "compute.googleapis.com",
    "iam.googleapis.com",
    "storage.googleapis.com",
    "iap.googleapis.com",
    "workflows.googleapis.com",
    "workflowexecutions.googleapis.com",
    "cloudbilling.googleapis.com",
    "cloudresourcemanager.googleapis.com",
)
# Check common launch and teardown operations. Conditional grants on a specific
# resource can differ from this project-level result.
_COMPUTE = (
    "compute.disks.create",
    "compute.disks.get",
    "compute.instances.create",
    "compute.instances.delete",
    "compute.instances.get",
    INVENTORY_PERMISSION,
    *PLANNING_PERMISSIONS,
    "compute.instances.setLabels",
    "compute.instances.setMetadata",
    "compute.instances.setServiceAccount",
    "compute.instances.setTags",
    "compute.subnetworks.use",
    "compute.zoneOperations.get",
)


def inspect(cloud):
    """Return read-only findings with name, status, detail and suggested fix."""
    return initialize(cloud)


def _access(cloud, project_url, worker_url):
    """Test the caller's permissions. Google exposes these read-only probes via POST."""
    missing = []
    for resource, permissions in (
        (project_url, _COMPUTE),
        (worker_url, ("iam.serviceAccounts.actAs",)),
    ):
        granted = cloud.call(
            resource + ":testIamPermissions", "POST", {"permissions": list(permissions)}
        )
        missing.extend(sorted(set(permissions) - set(granted.get("permissions", []))))
    if missing:
        return "warning", f"Unverified for {cloud.account} · " + ", ".join(missing)
    detail = f"Compute and worker attachment checks passed for {cloud.account}"
    if cloud.account != cloud.service_account:
        detail += ". For nested launches run vp doctor gcp on the worker."
    return "ok", detail


def _worker_role(cloud, apply, role, permissions):
    """Inspect or prepare an exact project role for the selected worker."""

    def plan(client):
        return network.role_plan(
            client, network.bindings(client), role, client.service_account, permissions
        )

    detail = f"{', '.join(permissions)} for {cloud.service_account}"
    if apply:
        if network.apply_setup(cloud, plan) and plan(cloud):
            return "error", f"Waiting for {detail}. Retry after IAM propagation."
    elif plan(cloud):
        return "error", f"Grant {detail} through {role}."
    return "ok", f"{role} for {cloud.service_account}"


def _inventory(cloud):
    """Exercise inventory directly on the worker."""
    detail = f"{INVENTORY_PERMISSION} for {cloud.service_account}"
    try:
        cloud.call("/aggregated/instances?maxResults=1&fields=kind")
    except ApiError as error:
        if error.status != 403:
            raise
        return "error", f"Check {detail}. {error}"
    return "ok", detail


def _planning(cloud, project_url):
    """Check effective read permissions without requiring IAM policy visibility."""
    try:
        result = cloud.call(
            project_url + ":testIamPermissions",
            "POST",
            {"permissions": list(PLANNING_PERMISSIONS)},
        )
    except ApiError as error:
        if error.status != 403:
            raise
        return "error", f"Cannot verify planning access for {cloud.account}. {error}"
    missing = sorted(set(PLANNING_PERMISSIONS) - set(result.get("permissions", [])))
    if missing:
        return "error", f"Missing {', '.join(missing)} for {cloud.account}"
    return "ok", f"CPU and GPU planning reads verified for {cloud.account}"


def worker_is_owner(cloud):
    """Check only the direct, unconditional project grant this CLI manages."""
    member = "serviceAccount:" + cloud.service_account
    return any(
        binding.get("role") == "roles/owner"
        and "condition" not in binding
        and member in binding.get("members", ())
        for binding in network.bindings(cloud)
    )


def check_tunnel_secret(cloud, resource):
    """Read version metadata only. Never request the secret payload or grant access."""
    project, name, version = resource.split("/")[1::2]
    try:
        data = cloud.call(
            f"https://secretmanager.googleapis.com/v1/{resource}?fields=state"
        )
    except ApiError as exc:
        if exc.status == 404:
            raise ValueError(
                f"Google Secret Manager could not find {name} version {version} in {project}. "
                "Pass --tunnel SECRET_NAME. The OpenAI tunnel ID belongs inside the secret."
            ) from None
        if exc.status == 403:
            raise ValueError(
                f"Cannot verify Google Secret Manager metadata for {name} in {project}. "
                "Check the selected account and secretmanager.versions.get permission."
            ) from None
        raise
    if data.get("state") != "ENABLED":
        raise ValueError(
            f"Google Secret Manager version {version} of {name} in {project} is "
            f"{data.get('state', 'unverified')}. Choose an enabled version."
        )


def ensure_tunnel_access(cloud, resource):
    """Confirm the selected worker's secret binding before provisioning compute."""
    match = re.fullmatch(
        r"projects/([a-z0-9-]+)/secrets/([A-Za-z0-9_-]+)/versions/[A-Za-z0-9_-]+",
        resource,
    )
    if not match:
        raise ValueError("Invalid tunnel secret reference")
    project, name = match.groups()
    url = f"https://secretmanager.googleapis.com/v1/projects/{project}/secrets/{name}"
    if cloud.account == cloud.service_account:
        # Nested launches already run as the identity that needs access.
        permission = "secretmanager.versions.access"
        result = cloud.call(
            url + ":testIamPermissions", "POST", {"permissions": [permission]}
        )
        if permission not in result.get("permissions", []):
            raise ValueError("Enable this tunnel from the launching computer first.")
        return
    if project != cloud.project:
        # Legacy, explicitly configured cross-project tunnels must be pre-authorized.
        return
    role = "roles/secretmanager.secretAccessor"
    member = "serviceAccount:" + cloud.service_account

    def granted():
        policy = cloud.call(url + ":getIamPolicy?options.requestedPolicyVersion=3")
        return any(
            b.get("role") == role
            and not b.get("condition")
            and member in b.get("members", [])
            for b in policy.get("bindings", [])
        )

    def plan(client):
        if granted():
            return []
        return [
            (
                "secrets",
                "add-iam-policy-binding",
                name,
                "--member=" + member,
                "--role=" + role,
                "--condition=None",
            )
        ]

    if network.apply_setup(cloud, plan) and not granted():
        raise RuntimeError(
            "Google has not confirmed worker access to the tunnel secret. Retry the launch."
        )


def set_worker_owner(cloud, enable):
    """Change one binding. Preserve conditional grants and all other members."""

    def plan(client):
        if worker_is_owner(client) == enable:
            return []
        return [
            (
                "projects",
                "add-iam-policy-binding" if enable else "remove-iam-policy-binding",
                client.project,
                "--member=serviceAccount:" + client.service_account,
                "--role=roles/owner",
                "--condition=None",
            )
        ]

    if network.apply_setup(cloud, plan) and worker_is_owner(cloud) != enable:
        raise RuntimeError(
            "Google has not confirmed the access change. Run vp doctor gcp."
        )


def initialize(cloud, *, apply=False):
    """Inspect project prerequisites and apply administrator changes after validation."""
    results = []
    admin = apply is True

    def check(name, fix, probe, *args):
        try:
            status, detail = probe(*args)
        except (
            RuntimeError,
            OSError,
            ValueError,
            KeyError,
            TypeError,
            subprocess.SubprocessError,
        ) as exc:
            # Users can launch in a prepared project without administrative visibility.
            limited = (
                name != "project"
                and not admin
                and (
                    isinstance(exc, PermissionError)
                    or isinstance(exc, ApiError)
                    and exc.status == 403
                )
            )
            status = "warning" if limited else "error"
            detail = ("Unverified · " if limited else "") + " ".join(str(exc).split())[
                :500
            ]
        results.append(
            {
                "name": name,
                "status": status,
                "detail": detail,
                "fix": "" if status == "ok" else fix,
            }
        )
        return status == "ok"

    project = cloud.project
    project_url = f"https://cloudresourcemanager.googleapis.com/v1/projects/{project}"
    number = None

    def project_info():
        nonlocal number
        if not re.fullmatch(r"[a-z][a-z0-9-]{4,28}[a-z0-9]", project or ""):
            return "error", "Expected a Google Cloud project ID"
        if nested and not admin and cloud.account:
            check("worker inventory", remedy, _inventory, cloud)
            check("worker planning", remedy, _planning, cloud, project_url)
        try:
            info = cloud.call(project_url)
        except ApiError as exc:
            if exc.status != 403:
                raise
            if nested and not admin:
                return (
                    "warning",
                    f"Worker cannot inspect administrator settings for {project}.",
                )
            # An unused project can expose Service Usage before Resource Manager.
            # The Compute resource ID is not the project number.
            api = "cloudresourcemanager.googleapis.com"
            service_info = cloud.call(
                f"https://serviceusage.googleapis.com/v1/projects/{project}/services/{api}"
            )
            parent = service_info.get("parent", "")
            if (
                service_info.get("state") != "DISABLED"
                or not re.fullmatch(r"projects/[0-9]+", parent)
                or service_info.get("name") != f"{parent}/services/{api}"
            ):
                raise
            number = parent.split("/")[1]
            return "ok", f"{project} · project number verified by Service Usage"
        if info["projectId"] != project or info["lifecycleState"] != "ACTIVE":
            return "error", f"Expected active project {project}"
        number = str(info["projectNumber"])
        if not number.isdigit():
            return "error", "Invalid project number"
        return "ok", project

    nested = cloud.account == cloud.service_account
    remedy = (
        f"Ask an administrator to run vp init --admin --gcp {project}."
    )
    if not check(
        "project",
        "Verify the project ID, Resource Manager API and project read access.",
        project_info,
    ):
        return results

    email = cloud.service_account or ""
    suffix = f"@{project}.iam.gserviceaccount.com"
    account_id = email.removesuffix(suffix)
    cleanup = "allocate-cleanup" + suffix
    if (
        not email.endswith(suffix)
        or not re.fullmatch(r"[a-z][a-z0-9-]{4,28}[a-z0-9]", account_id)
        or email in (cleanup, getattr(cloud.settings, "cleanup_service_account", None))
        or admin
        and (not cloud.account or cloud.account in (email, cleanup))
    ):
        results.append(
            {
                "name": "worker",
                "status": "error",
                "detail": "Expected separate worker, cleanup and administrator identities.",
                "fix": "Choose a dedicated worker service account in this project and run setup as an administrator.",
            }
        )
        return results

    def service(api, enable):
        url = f"https://serviceusage.googleapis.com/v1/projects/{number}/services/{api}"
        state = cloud.call(url)["state"]
        if state == "ENABLED":
            return "ok", state
        if state != "DISABLED" or not enable:
            return "error", state
        operation = cloud.call(url + ":enable", "POST", {})
        # Activation is asynchronous. Poll only the returned operation and
        # confirm service state before account, firewall or workflow writes.
        for _ in range(4):
            if (
                operation.get("done")
                or operation.get("error")
                or not operation.get("name")
            ):
                break
            time.sleep(2)
            operation = cloud.call(
                "https://serviceusage.googleapis.com/v1/" + operation["name"]
            )
        if operation.get("error"):
            return "error", operation["error"]["message"]
        if cloud.call(url)["state"] == "ENABLED":
            return "ok", "ENABLED"
        return (
            "error",
            f"Activation pending for {api}. Retry vp init --admin after propagation.",
        )

    def billing():
        url = f"https://cloudbilling.googleapis.com/v1/projects/{project}/billingInfo"
        try:
            info = cloud.call(url)
        except ApiError as exc:
            if not admin or exc.status != 403:
                raise
            # On first use Google may require this API before it reveals billing.
            status, detail = service("cloudbilling.googleapis.com", True)
            if status != "ok":
                return status, detail
            # Service Usage can report ENABLED before billing accepts the first read.
            for delay in (0, 1, 2, 4, 8):
                if delay:
                    time.sleep(delay)
                try:
                    info = cloud.call(url)
                    break
                except ApiError as retry:
                    if retry.status != 403 or delay == 8:
                        raise
        if info.get("billingEnabled") is True:
            return "ok", "Billing enabled"
        return "error", "Billing disabled or unconfirmed"

    billed = check(
        "billing",
        "Verify billing and allow the Cloud Billing and Service Usage APIs.",
        billing,
    )
    write = admin and billed
    services_ready = True
    for api in SERVICES:
        if getattr(cloud.settings, "nat", "ephemeral") == "existing" and api.startswith(
            "workflow"
        ):
            continue
        ok = check(
            api,
            f"Ask an administrator to run vp init --admin --gcp {project} and allow service reads.",
            service,
            api,
            write,
        )
        services_ready = services_ready and ok

    base = f"{network.IAM}/projects/{project}/serviceAccounts"
    worker_url = f"{base}/{email}"

    def worker():
        account = cloud.call(worker_url, missing=True)
        if account is None and write and services_ready:
            try:
                cloud.call(
                    base,
                    "POST",
                    {
                        "accountId": account_id,
                        "serviceAccount": {"displayName": "dgcloud worker"},
                    },
                )
            except ApiError as exc:
                if exc.status != 409:
                    raise
            account = cloud.call(worker_url, missing=True)
        if account is None:
            return "error", f"Missing worker {email}"
        if account["email"] != email or account.get("disabled"):
            return "error", f"Expected active worker {email}"
        return "ok", email

    worker_ready = check(
        "worker",
        "Have an administrator provision a separate active worker and allow IAM reads.",
        worker,
    )
    if not nested and (not admin or (write and services_ready and worker_ready)):
        for label, role, permissions in (
            ("worker inventory", INVENTORY_ROLE, (INVENTORY_PERMISSION,)),
            ("worker planning", PLANNING_ROLE, PLANNING_PERMISSIONS),
        ):
            check(label, remedy, _worker_role, cloud, admin, role, permissions)
    check(
        "nested compute" if nested else "compute access",
        f"Ask an administrator to check the listed Compute permissions in {project} "
        f"and iam.serviceAccounts.actAs on {email} for {cloud.account}.",
        _access,
        cloud,
        project_url,
        worker_url,
    )
    regions = diagnostic_regions(cloud.settings)
    for region in dict.fromkeys(("", *regions)):
        check(
            f"quota/{region or 'global'}",
            "Check Compute quota visibility, release capacity or request a quota increase.",
            _quota,
            cloud,
            region,
        )
    return results


def _quota(cloud, region):
    """Report CPU and GPU headroom. Launch planning checks exact shapes."""
    if region and not re.fullmatch(r"[a-z]+-[a-z]+[0-9]+", region):
        return "error", "Invalid region"
    info = cloud.call(f"/regions/{region}" if region else "")
    metrics = (
        {
            "CPUS",
            "E2_CPUS",
            "NVIDIA_L4_GPUS",
            "PREEMPTIBLE_CPUS",
            "PREEMPTIBLE_NVIDIA_L4_GPUS",
        }
        if region
        else {"CPUS_ALL_REGIONS", "GPUS_ALL_REGIONS"}
    )
    remaining = {}
    for quota in info["quotas"]:
        metric = quota["metric"]
        if metric in metrics:
            remaining[metric] = quota["limit"] - quota["usage"]
    if not remaining:
        return "warning", "CPU and GPU quota unavailable"
    detail = ", ".join(f"{key} free {value:g}" for key, value in remaining.items())
    if region and "CPUS" not in remaining:
        return "warning", detail + ", CPU quota unavailable"
    return ("warning" if min(remaining.values()) <= 0 else "ok"), detail
