"""Manage outbound access for private workers on the regional default subnet."""

import hashlib
import json
import os
import re
import subprocess
import time
import urllib.parse
from pathlib import Path
from tempfile import NamedTemporaryFile

from . import progress
from .cloud import ApiError

SSH_TAG = "vp-ssh"
SOURCE = Path(__file__).with_name("nat.yaml")
IAM = "https://iam.googleapis.com/v1"
EXECUTIONS = "https://workflowexecutions.googleapis.com/v1"
ADMIN = "Ask a project administrator to run vp init --admin."
SUBNET_TTL = 7 * 24 * 60 * 60

# Workflows IAM is project-scoped. Workers can start and inspect runs, but
# cancellation would let a worker strand a temporary gateway.
INVOKE = ("workflows.executions.create", "workflows.executions.get")
CLEANUP = (
    "compute.instances.list",
    "compute.networks.updatePolicy",
    "compute.regionOperations.get",
    "compute.routers.create",
    "compute.routers.delete",
    "compute.routers.get",
)


def _gcloud(cloud, *args):
    """Bind every network administration request to the selected identity."""
    result = subprocess.run(
        [
            "gcloud",
            *args,
            f"--project={cloud.project}",
            f"--account={cloud.account}",
            "--quiet",
            "--format=json",
        ],
        check=False,
        capture_output=True,
        text=True,
        timeout=180,
    )
    if result.returncode:
        reason = next(
            (line for line in result.stderr.splitlines() if line.startswith("ERROR:")),
            "Check API access and project permissions.",
        )
        if args[:2] == ("projects", "get-iam-policy") and (
            "PERMISSION_DENIED" in reason or "does not have permission" in reason
        ):
            raise PermissionError(
                "Project IAM policy is visible only to an administrator."
            )
        raise RuntimeError(f"{cloud.project}: {reason[:350]} {ADMIN}")
    return result.stdout


def bindings(cloud):
    """Read project IAM for onboarding."""
    policy = _gcloud(cloud, "projects", "get-iam-policy", cloud.project)
    return json.loads(policy).get("bindings", [])


def apply_setup(cloud, plan):
    """Run a complete, preflighted administrator plan. Return whether it changed anything."""
    if cloud.account == cloud.service_account:
        raise ValueError(f"Workers cannot administer their project. {ADMIN}")
    if not cloud.service_account.endswith(f"@{cloud.project}.iam.gserviceaccount.com"):
        raise ValueError("Choose a worker service account in the selected project.")
    commands = plan(cloud)
    for command in commands:
        _gcloud(cloud, *command)
    return bool(commands)


def role_plan(cloud, policy, name, member, permissions):
    """Plan a project role and binding after checking the exact permission set."""
    commands = []
    role = f"projects/{cloud.project}/roles/{name}"
    info = cloud.call(f"{IAM}/{role}", missing=True)
    if info is None:
        commands.append(
            (
                "iam",
                "roles",
                "create",
                name,
                f"--title={name}",
                "--stage=GA",
                "--permissions=" + ",".join(permissions),
            )
        )
    elif (
        info.get("deleted")
        or info.get("stage") == "DISABLED"
        or set(info["includedPermissions"]) != set(permissions)
    ):
        raise ValueError(
            f"Conflicting role {role}. Ask an administrator to review its permissions."
        )
    principal = "serviceAccount:" + member
    if not any(
        b["role"] == role and principal in b["members"] and "condition" not in b
        for b in policy
    ):
        commands.append(
            (
                "projects",
                "add-iam-policy-binding",
                cloud.project,
                f"--member={principal}",
                f"--role={role}",
                "--condition=None",
            )
        )
    return commands


def _manager(cloud):
    return cloud.call(
        "https://workflows.googleapis.com/v1/" + cloud.workflow, missing=True
    )


def _plan(cloud):
    """Compute missing administrative steps without creating a router or VM."""
    cleanup = f"vp-cleanup@{cloud.project}.iam.gserviceaccount.com"
    if cleanup == cloud.service_account or cleanup == cloud.account:
        raise ValueError("Reserve the cleanup identity for the NAT workflow.")
    manager = _manager(cloud)
    if manager and manager.get("labels", {}).get("managed_by") != "vp":
        raise ValueError(f"{cloud.workflow} already exists outside vp.")
    account = cloud.call(
        f"{IAM}/projects/{cloud.project}/serviceAccounts/{cleanup}",
        missing=True,
    )
    commands = []
    if account is None:
        commands.append(
            (
                "iam",
                "service-accounts",
                "create",
                "vp-cleanup",
                "--display-name=vp NAT cleanup",
            )
        )
    elif account["email"] != cleanup or account.get("disabled"):
        raise ValueError(f"Expected an active cleanup identity for {cleanup}.")

    policy = bindings(cloud)
    for name, member, permissions in (
        ("vpNatCleanup", cleanup, CLEANUP),
        ("vpNatInvoker", cloud.service_account, INVOKE),
    ):
        commands.extend(role_plan(cloud, policy, name, member, permissions))

    # Workflows can return the service account's email or numeric identity.
    if not (
        manager
        and account
        and manager.get("state") == "ACTIVE"
        and manager.get("serviceAccount", "").split("/")[-1]
        in (cleanup, account.get("uniqueId"))
        and manager.get("sourceContents", "").strip() == SOURCE.read_text().strip()
    ):
        commands.append(
            (
                "workflows",
                "deploy",
                cloud.workflow.rsplit("/", 1)[-1],
                f"--location={cloud.settings.workflow_region}",
                "--labels=managed_by=vp",
                f"--service-account={cleanup}",
                f"--source={SOURCE}",
            )
        )
    return commands


def ready(cloud):
    """Inspect the cleanup workflow, service account and grants without mutation."""
    return not _plan(cloud)


def setup(cloud):
    """Explicit administrator setup for ephemeral NAT. Existing-only mode skips this."""
    progress.stage("Checking NAT cleanup setup")
    try:
        return apply_setup(cloud, _plan)
    except ApiError as exc:
        raise RuntimeError(f"{exc} {ADMIN}") from exc


def _executions(cloud):
    return f"{EXECUTIONS}/{cloud.workflow}/executions"


def covers(nat, subnet):
    if (
        nat.get("type", "PUBLIC") != "PUBLIC"
        or nat.get("natIpAllocateOption") not in ("AUTO_ONLY", "MANUAL_ONLY")
        or "ENDPOINT_TYPE_VM" not in nat.get("endpointTypes", ["ENDPOINT_TYPE_VM"])
    ):
        return False
    scope = nat.get("sourceSubnetworkIpRangesToNat")
    if scope in (
        "ALL_SUBNETWORKS_ALL_IP_RANGES",
        "ALL_SUBNETWORKS_ALL_PRIMARY_IP_RANGES",
    ):
        return True
    return scope == "LIST_OF_SUBNETWORKS" and any(
        entry["name"] == subnet
        and {"PRIMARY_IP_RANGE", "ALL_IP_RANGES"}.intersection(
            entry["sourceIpRangesToNat"]
        )
        for entry in nat.get("subnetworks", [])
    )


def gateway(cloud, region, router, subnet, *, check_owner=True):
    """Only a live execution owning this dedicated router can promise cleanup."""
    for nat in router.get("nats", []):
        if not covers(nat, subnet):
            continue
        name = router["name"]
        info = {
            "subnet": subnet,
            "create": False,
            "router": name,
            "id": router["id"],
            "nat": nat["name"],
            "managed": False,
        }
        if not check_owner:
            return info
        owner = re.fullmatch(
            r"vp-([a-f0-9]{8}(?:-[a-f0-9]{4}){3}-[a-f0-9]{12})", name
        )
        if owner and router.get("description") == name and nat["name"] == name:
            run = cloud.call(f"{_executions(cloud)}/{owner[1]}", missing=True) or {}
            info.update(execution=owner[1], state=run.get("state", "UNKNOWN"))
            info["managed"] = (
                info["state"] == "ACTIVE"
                and json.loads(run.get("argument", "{}")).get("region") == region
                and len(router["nats"]) == 1
                and nat.get("natIpAllocateOption") == "AUTO_ONLY"
                and nat.get("sourceSubnetworkIpRangesToNat") == "LIST_OF_SUBNETWORKS"
                and len(nat.get("subnetworks", [])) == 1
                and not router.get("interfaces")
                and not router.get("bgpPeers")
            )
        return info
    return None


def _subnet(cloud, region, *, cached):
    """Cache only default-subnet identity and Google API access, never permission or capacity."""
    resource = f"/regions/{region}/subnetworks/default"
    if cached is None:
        return cloud.call(resource)
    identity = json.dumps([cloud.project, cloud.account, resource]).encode()
    path = (
        Path.home()
        / ".cache/vp/subnets-v1"
        / (hashlib.sha256(identity).hexdigest() + ".json")
    )
    if cached:
        try:
            entry = json.loads(path.read_text())
            if (
                type(entry["privateIpGoogleAccess"]) is bool
                and isinstance(entry["selfLink"], str)
                and entry["selfLink"].endswith(resource)
                and isinstance(entry["network"], str)
                and entry["network"].endswith("/global/networks/default")
                and 0 <= time.time() - entry["time"] < SUBNET_TTL
            ):
                return entry
        except (OSError, ValueError, KeyError, TypeError, OverflowError):
            pass
    sub = cloud.call(resource)
    if not sub["network"].endswith("/global/networks/default"):
        raise ValueError("Expected the regional default-network subnet")
    entry = {
        "time": time.time(),
        "network": sub["network"],
        "selfLink": sub["selfLink"],
        "privateIpGoogleAccess": sub.get("privateIpGoogleAccess") is True,
    }
    try:
        path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        with NamedTemporaryFile(mode="w", dir=path.parent, delete=False) as tmp:
            json.dump(entry, tmp)
        os.replace(tmp.name, path)
    except OSError:
        pass
    return entry


def egress(cloud, region, policy="ephemeral", *, cached=False):
    """Inspect with policy=None. Enforce the launch policy again at admission."""
    if policy not in (None, "ephemeral", "existing", "auto", "private"):
        raise ValueError("Expected auto, private, ephemeral or existing NAT")
    sub = _subnet(cloud, region, cached=cached if policy == "auto" else None)
    if not sub["network"].endswith("/global/networks/default"):
        raise ValueError("Expected the regional default-network subnet")
    result = {"subnet": sub["selfLink"], "create": True}
    if policy in ("auto", "private"):
        if sub.get("privateIpGoogleAccess") is True:
            return dict(result, create=False, private_google_access=True)
        if policy == "private":
            raise ValueError(f"Private Google Access is disabled on the default subnet in {region}")
        policy = "ephemeral"
    path = f"/regions/{region}/routers"
    query = ""
    while True:
        page = cloud.call(path + query)
        for router in page.get("items", []):
            if router["network"] != sub["network"]:
                continue
            if found := gateway(
                cloud, region, router, sub["selfLink"], check_owner=policy != "existing"
            ):
                if policy == "ephemeral" and not found["managed"]:
                    raise ValueError(
                        f"{found['nat']} in {region} has no confirmed automatic cleanup. Use --nat existing to reuse it."
                    )
                return found
        if not page.get("nextPageToken"):
            if policy == "existing":
                raise ValueError(
                    f"No existing Cloud NAT covers the default subnet in {region}"
                )
            return result
        query = "?" + urllib.parse.urlencode({"pageToken": page["nextPageToken"]})


def ensure(cloud, region, policy="ephemeral"):
    progress.stage(f"Checking network in {region}")
    network = egress(cloud, region, policy)
    if not network["create"]:
        return network
    progress.stage(f"Waiting for Cloud NAT in {region}")
    # One execution creates a dedicated router and remains its sole cleanup
    # owner. A disconnected client cannot strand an unmonitored gateway.
    try:
        execution = cloud.call(
            _executions(cloud), "POST", {"argument": json.dumps({"region": region})}
        )
    except ApiError as exc:
        if (
            exc.status in (403, 404)
            or "SERVICE_DISABLED" in str(exc)
            or "has not been used" in str(exc)
        ):
            raise RuntimeError(
                f"Cannot start NAT cleanup for {region}. {exc} {ADMIN}"
            ) from exc
        raise
    url = EXECUTIONS + "/" + execution["name"]
    for _ in range(60):
        time.sleep(3)
        state = cloud.call(url)
        progress.detail(state["state"].lower())
        network = egress(cloud, region, policy)
        if not network["create"]:
            # A concurrent launch might have won the subnet claim.
            return network
        if state["state"] not in ("ACTIVE", "QUEUED"):
            raise RuntimeError(
                f"NAT workflow {url}: {state.get('error', state['state'])}"
            )
    raise TimeoutError(f"Waiting for NAT, inspect {url}")


def summary(net):
    """Describe the gateway decision for the selected region."""
    if net.get("private_google_access"):
        return "Private"
    if net["create"]:
        return "New"
    return "Shared" if net.get("managed") else "Existing"


def aggregated(cloud, resource, fields):
    query = {"fields": f"items/*/{resource}({fields}),nextPageToken,unreachables"}
    while True:
        page = cloud.call(f"/aggregated/{resource}?" + urllib.parse.urlencode(query))
        if page.get("unreachables"):
            raise RuntimeError(f"Incomplete {resource} inventory. Retry vp nat.")
        for scope, group in page.get("items", {}).items():
            for item in group.get(resource, []):
                yield scope.split("/")[-1], item
        if not page.get("nextPageToken"):
            return
        query["pageToken"] = page["nextPageToken"]


def private_vms(cloud):
    """Match the workflow's dependency check, including stopped and unrelated VMs."""
    result = {}
    for zone, vm in aggregated(
        cloud, "instances", "name,status,networkInterfaces(subnetwork,accessConfigs)"
    ):
        for nic in vm["networkInterfaces"]:
            if nic.get("subnetwork") and not nic.get("accessConfigs"):
                result.setdefault(nic["subnetwork"], []).append(
                    {"name": vm["name"], "zone": zone, "status": vm["status"]}
                )
    return result


def inventory(cloud, region=None):
    if region:
        rows = {region: egress(cloud, region, None)}
    else:
        rows = {}
        for location, router in aggregated(
            cloud, "routers", "name,id,description,network,nats,interfaces,bgpPeers"
        ):
            if not router["network"].endswith("/global/networks/default"):
                continue
            subnet = (
                router["network"].split("/global/networks/")[0]
                + f"/regions/{location}/subnetworks/default"
            )
            if net := gateway(cloud, location, router, subnet):
                rows[location] = net
    vms = private_vms(cloud) if rows else {}
    return [
        dict(region=loc, **net, workers=vms.get(net["subnet"], []))
        for loc, net in sorted(rows.items())
    ]


def show(cloud, region, as_json):
    progress.stage("Checking Cloud NAT")
    rows = inventory(cloud, region)
    if region and rows[0]["create"]:
        manager = _manager(cloud)
        rows[0]["workflow"] = (manager or {}).get("state", "MISSING")
    if as_json:
        print(json.dumps(rows[0] if region else rows, indent=2))
    elif region:
        row = rows[0]
        print(f"{region}  ·  default subnet")
        if row["create"]:
            if row["workflow"] == "ACTIVE":
                print("No gateway. The next launch creates a temporary NAT and router.")
            else:
                print(f"No gateway. {ADMIN}")
        else:
            print(f"NAT       {row['nat']}\nRouter    {row['router']}")
            if row.get("execution"):
                print(f"Workflow  {row['execution']}  {row['state']}")
            if row["managed"]:
                print("Automatic cleanup after the last private VM is released.")
            else:
                print("No confirmed cleanup. Reuse requires --nat existing.")
        for vm in row["workers"]:
            print(f"  {vm['name']}  {vm['zone']}  {vm['status']}")
    elif rows:
        print("REGION               PRIVATE VMS  CLEANUP    NAT")
        for row in rows:
            cleanup = "automatic" if row["managed"] else "external"
            print(
                f"{row['region']:<21}{len(row['workers']):>11}  {cleanup:<9}  {row['nat']}"
            )
    else:
        print("No Cloud NAT gateways cover the default worker subnets.")


def after_release(cloud, region, prior):
    """Observe only. Deletion belongs to the workflow even after client disconnect."""
    if not prior.get("managed"):
        return f"Existing NAT {prior['nat']} left in place."
    try:
        progress.stage(f"Checking NAT cleanup in {region}")
        router = cloud.call(
            f"/regions/{region}/routers/{prior['router']}", missing=True
        )
        if not router or router["id"] != prior["id"]:
            return f"Temporary router and NAT in {region} removed."
        current = gateway(cloud, region, router, prior["subnet"])
        if (
            current
            and current["managed"]
            and current["execution"] == prior["execution"]
        ):
            count = len(private_vms(cloud).get(prior["subnet"], []))
            if count:
                unit = "VM" if count == 1 else "VMs"
                return f"Temporary NAT in {region} retained for {count} private {unit}."
            return (
                f"Cloud NAT in {region} is idle. The workflow checks for private VMs every 4 minutes.\n"
                "If it finds none, it checks again 30 seconds later before removing the gateway and router."
            )
    except (RuntimeError, ValueError, OSError, KeyError):
        pass
    return f"Could not confirm NAT cleanup. Run vp nat inspect {region}."
