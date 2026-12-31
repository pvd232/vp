"""Private regional storage for runtime layers, separate from writable saves."""

import hashlib
import re
from dataclasses import dataclass
from itertools import product
from urllib.parse import urlencode

from . import project
from .cloud import TROUBLESHOOT, ApiError
from .environment import CACHE_PREFIX

ROLES = ("worker", "builder", "publisher")
AREAS = ("candidate", "committed", "control")
OPERATIONS = ("get", "create", "delete", "update")
REQUIRED = {
    ("worker", "committed", "get"),
    ("builder", "candidate", "create"),
    ("publisher", "candidate", "get"),
    ("publisher", "committed", "get"),
    ("publisher", "committed", "create"),
}


def authorize(scope_matches, bucket_private, bindings_allowed, observed):
    """Require the exact access matrix, including absence of unintended writes."""
    return (
        scope_matches and bucket_private and bindings_allowed and observed == REQUIRED
    )


@dataclass(frozen=True)
class Policy:
    """Administrator input. Never load from a checkout or infer from live grants."""

    project: str
    scope: str
    worker: str
    builder: str
    publisher: str
    inherited: dict[str, str]  # Reviewed full resource names and IAM policy etags
    allow_project_defaults: bool = False
    managed_folders: bool = False

    def bucket(self, zone):
        """All zones in the same region and trust boundary share one bucket."""
        match = re.fullmatch(r"([a-z]+(?:-[a-z]+)+[0-9]+)-[a-z]", zone)
        if not match:
            raise ValueError("Expected a Compute Engine zone")
        region = match[1]
        identity = (
            f"{self.project}\0{self.scope}\0{self.worker}\0"
            f"{self.builder}\0{self.publisher}\0{region}"
        )
        return CACHE_PREFIX + hashlib.sha256(identity.encode()).hexdigest()[:40]


def validate(cloud, policy, scope):
    account = (
        r"[a-z][a-z0-9-]{4,28}[a-z0-9]@"
        + re.escape(cloud.project)
        + r"\.iam\.gserviceaccount\.com"
    )
    principals = (policy.worker, policy.builder, policy.publisher)
    if (
        policy.project != cloud.project
        or policy.worker != cloud.service_account
        or not re.fullmatch("[0-9a-f]{64}", scope)
        or policy.scope != scope
        or len(set(principals)) != 3
        or cloud.account.lower() in principals
        or not all(re.fullmatch(account, principal) for principal in principals)
        or not policy.inherited
        or not all(
            isinstance(version, str)
            and version
            and re.fullmatch(
                r"//cloudresourcemanager[.]googleapis[.]com/(projects|folders|organizations)/[a-z0-9-]+",
                resource,
            )
            for resource, version in policy.inherited.items()
        )
        or type(policy.allow_project_defaults) is not bool
        or type(policy.managed_folders) is not bool
        or policy.managed_folders
        and (policy.allow_project_defaults or len(policy.inherited) != 1)
    ):
        raise ValueError(
            "Check the runtime project, approved audience and service accounts"
        )


def _bindings_allowed(policy, name, bindings):
    """Accept only exact object prefixes and explicitly reviewed GCS defaults."""
    allowed = set()
    for role, area, operation in REQUIRED:
        suffix = {"get": "Viewer", "create": "Creator"}[operation]
        prefix = f"projects/_/buckets/{name}/objects/{area}/"
        allowed.add(
            (
                "roles/storage.object" + suffix,
                "serviceAccount:" + getattr(policy, role),
                f'resource.name.startsWith("{prefix}")',
            )
        )
    if policy.allow_project_defaults:
        for team, access in (
            ("Owner", "Owner"),
            ("Editor", "Owner"),
            ("Viewer", "Reader"),
        ):
            for kind in ("Bucket", "Object"):
                allowed.add(
                    (
                        f"roles/storage.legacy{kind}{access}",
                        f"project{team}:{policy.project}",
                        None,
                    )
                )
    for binding in bindings:
        if not binding.get("members"):
            return False
        expression = binding.get("condition", {}).get("expression")
        for member in binding["members"]:
            if (binding["role"], member, expression) not in allowed:
                return False
    return True


def _effective(cloud, approved, principal, resource, permission, **context):
    """Never treat hidden policies, changed inheritance or an unknown as a denial."""
    request = {
        "principal": principal,
        "fullResourceName": resource,
        "permission": permission,
        **context,
    }
    response = cloud.call(TROUBLESHOOT, "POST", {"accessTuple": request})
    policies = response.get("allowPolicyExplanation", {}).get("explainedPolicies", [])
    versions = {
        entry.get("fullResourceName"): entry.get("policy", {}).get("etag")
        for entry in policies
    }
    # GCS may omit its own etag here. Read it directly before and after the probes.
    if resource.startswith("//storage.googleapis.com/") and resource in versions:
        versions[resource] = versions[resource] or approved[resource]
    if len(versions) != len(policies) or versions != approved:
        raise ValueError(
            "Runtime access policies changed or are hidden. Request administrator review."
        )
    state = response.get("overallAccessState")
    if state not in ("CAN_ACCESS", "CANNOT_ACCESS"):
        raise ValueError(f"Cannot verify {permission} for {principal}")
    return state == "CAN_ACCESS"


def _observed(cloud, policy, name, etag):
    """The bucket owns the policy. Its conditions evaluate the object name."""
    resource = f"//storage.googleapis.com/projects/_/buckets/{name}"
    approved = {**policy.inherited, resource: etag}
    grants = set()
    for role, area, op in product(ROLES, AREAS, OPERATIONS):
        obj = {
            "service": "storage.googleapis.com",
            "type": "storage.googleapis.com/Object",
            "name": f"projects/_/buckets/{name}/objects/{area}/probe",
        }
        if _effective(
            cloud,
            approved,
            getattr(policy, role),
            resource,
            "storage.objects." + op,
            conditionContext={"resource": obj},
        ):
            grants.add((role, area, op))
    return grants


def _lookup(cloud, policy, url, spec, create, parent):
    info = cloud.call(url, missing=True)
    if info is not None or not create:
        return info
    if policy.managed_folders:
        raise ValueError("Ask an administrator to prepare the managed runtime folders")
    if not policy.allow_project_defaults or not _effective(
        cloud, policy.inherited, cloud.account, parent, "storage.buckets.create"
    ):
        raise ValueError("Ask an administrator to prepare the private runtime bucket")
    target = project.STORAGE + "?" + urlencode({"project": cloud.project})
    try:
        cloud.call(target, "POST", spec)
    except ApiError as error:
        if error.status != 409:
            raise
    # Concurrent creation conveys no trust. Verify the winner like any existing bucket.
    return cloud.call(url)


def ensure(cloud, policy, zone, scope, *, create=False):
    """Return a verified bucket or None for an absent bucket in a read-only plan."""
    validate(cloud, policy, scope)
    name = policy.bucket(zone)
    region = zone.rsplit("-", 1)[0]
    number = project.project_number(cloud)
    project_resource = "//cloudresourcemanager.googleapis.com/projects/"
    parents = {
        project_resource + key for key in (cloud.project, number)
    } & policy.inherited.keys()
    if len(parents) != 1:
        raise ValueError("Missing administrator review of project access")
    url = f"{project.STORAGE}/{name}"
    spec = {
        "name": name,
        "location": region,
        "storageClass": "STANDARD",
        "labels": {"managed-by": "vp-runtime", "audience": scope[:40]},
        "iamConfiguration": {
            "uniformBucketLevelAccess": {"enabled": True},
            "publicAccessPrevention": "enforced",
        },
    }
    try:
        info = _lookup(cloud, policy, url, spec, create, parents.pop())
        if info is None and not create:
            return None
        scope_matches = (
            info.get("name") == name
            and str(info.get("projectNumber")) == number
            and info.get("location", "").lower() == region
            and info.get("storageClass") == "STANDARD"
            and spec["labels"].items() <= info.get("labels", {}).items()
            and not info.get("lifecycle", {}).get("rule")
        )
        iam = info.get("iamConfiguration", {})
        private = (
            iam.get("uniformBucketLevelAccess", {}).get("enabled") is True
            and iam.get("publicAccessPrevention") == "enforced"
        )
        if not scope_matches or not private:
            raise ValueError(
                f"Unsafe or mismatched regional runtime bucket gs://{name}"
            )
        policy_url = url + "/iam?optionsRequestedPolicyVersion=3"
        binding = cloud.call(policy_url)
        # GCS omits an empty bindings array. Require the complete, resource-bound
        # response in that case, and only for the managed-folder policy.
        if (
            policy.managed_folders
            and "bindings" not in binding
            and binding.get("kind") == "storage#policy"
            and binding.get("resourceId") == f"projects/_/buckets/{name}"
        ):
            binding = {**binding, "bindings": []}
        if not binding.get("etag") or not isinstance(binding.get("bindings"), list):
            raise ValueError("Missing runtime bucket policy evidence")
        if policy.managed_folders:
            from . import cache_access

            allowed = not binding["bindings"]
            observed = cache_access.observed(cloud, policy, name) if allowed else set()
        else:
            allowed = _bindings_allowed(policy, name, binding["bindings"])
            observed = (
                _observed(cloud, policy, name, binding["etag"]) if allowed else set()
            )
        if not authorize(scope_matches, private, allowed, observed):
            raise ValueError(
                f"Ask an administrator to check runtime access on gs://{name}"
            )
        if cloud.call(policy_url).get("etag") != binding["etag"]:
            raise ValueError("Runtime bucket policy changed during verification")
        current = cloud.call(url)
        if (
            not info.get("metageneration")
            or current.get("metageneration") != info["metageneration"]
        ):
            raise ValueError("Runtime bucket metadata changed during verification")
    except ApiError as error:
        if error.status != 403:
            raise
        raise RuntimeError(
            f"Cannot verify gs://{name}. Ask an administrator to check runtime access."
        ) from error
    return name
