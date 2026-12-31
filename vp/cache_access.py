"""Explicit project trust for pre-provisioned managed folders.

The launcher cannot audit hidden ancestors. An administrator must review that
risk, including group membership and object-specific conditions, for this scope.
The checks here measure actual service accounts at the three folder resources.
"""

import re
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from urllib.parse import quote, urlencode

from . import cache_storage, project
from .cache_storage import AREAS, OPERATIONS, REQUIRED, ROLES
from .cloud import Cloud
from .project import STORAGE

_SCOPE = "https://www.googleapis.com/auth/devstorage.read_write"
_CREDENTIALS = "https://iamcredentials.googleapis.com/v1/projects/-/serviceAccounts/"
_PERMISSIONS = {"storage.objects." + op for op in OPERATIONS}
_POLICY = "/iam?optionsRequestedPolicyVersion=3"


class Principal(Cloud):
    """Short-lived storage credentials. Never change the active gcloud account."""

    def __init__(self, launcher, account):
        if not re.fullmatch(
            r"[a-z][a-z0-9-]{4,28}[a-z0-9]@"
            + re.escape(launcher.project)
            + r"\.iam\.gserviceaccount\.com",
            account,
        ):
            raise ValueError("Expected an in-project runtime service account")
        self.launcher = launcher
        super().__init__(replace(launcher.settings, account=account))

    def refresh(self):
        start = time.monotonic()
        result = self.launcher.call(
            _CREDENTIALS + self.account + ":generateAccessToken",
            "POST",
            {"scope": [_SCOPE], "lifetime": "600s"},
        )
        if not result.get("accessToken"):
            raise ValueError("Missing runtime storage credential")
        self.token = result["accessToken"]
        self.renew = start + 540

    def call(self, path, method="GET", body=None, *, missing=False):
        if not path.startswith(
            (
                "https://storage.googleapis.com/storage/v1/b/",
                "https://storage.googleapis.com/upload/storage/v1/b/",
            )
        ):
            raise ValueError("Runtime credentials are restricted to GCS")
        if time.monotonic() >= self.renew:
            self.refresh()
        return super().call(path, method, body, missing=missing)


def _project(cloud, policy, pool):
    """A project etag does not cover changes to the permissions in a custom role."""
    url = f"https://cloudresourcemanager.googleapis.com/v1/projects/{cloud.project}:getIamPolicy"
    response = cloud.call(url, "POST", {"options": {"requestedPolicyVersion": 3}})
    if list(policy.inherited.values()) != [response.get("etag")] or not response.get(
        "bindings"
    ):
        raise ValueError("Runtime project policy needs administrator review")
    principals = {"serviceAccount:" + getattr(policy, role) for role in ROLES}
    roles = {
        b["role"] for b in response["bindings"] if principals.intersection(b["members"])
    }

    def check(role):
        if not re.fullmatch(
            r"(?:(?:projects|organizations)/[a-z0-9-]+/)?roles/[a-zA-Z0-9_.]+", role
        ):
            raise ValueError("Unrecognized runtime project role")
        permissions = cloud.call("https://iam.googleapis.com/v1/" + role).get(
            "includedPermissions"
        )
        if not permissions or any(
            p.startswith("storage.")
            or p
            in {
                "resourcemanager.projects.setIamPolicy",
                "iam.serviceAccounts.setIamPolicy",
                "iam.serviceAccounts.getAccessToken",
                "iam.serviceAccounts.actAs",
            }
            for p in permissions
        ):
            raise ValueError(f"Review broad runtime project role {role}")

    list(pool.map(check, roles))


def _bindings(cloud, policy, area):
    if area == "control":
        return {("roles/storage.objectUser", "user:" + cloud.account)}
    roles = {
        "get": "roles/storage.objectViewer",
        "create": "roles/storage.objectCreator",
    }
    return {
        (roles[operation], "serviceAccount:" + getattr(policy, role))
        for role, prefix, operation in REQUIRED
        if prefix == area
    }


def _folder(bucket, area):
    return f"{STORAGE}/{bucket}/managedFolders/" + quote(area + "/", safe="")


def _inventory(cloud, bucket):
    listing = f"{STORAGE}/{bucket}/managedFolders"
    seen = {}
    page = listing
    tokens = set()
    while True:
        result = cloud.call(page)
        for item in result.get("items", []):
            name = item["name"]
            if (
                name in seen
                or item["bucket"] != bucket
                or not item.get("metageneration")
            ):
                raise ValueError("Invalid managed folder inventory")
            seen[name] = (item["createTime"], item["metageneration"])
        token = result.get("nextPageToken")
        if not token:
            break
        if token in tokens:
            raise ValueError("Repeated managed folder page")
        tokens.add(token)
        page = listing + "?" + urlencode({"pageToken": token})
    if seen.keys() != {area + "/" for area in AREAS}:
        raise ValueError(
            "Expected only candidate/, committed/ and control/ managed folders"
        )

    return seen


def _snapshot(cloud, policy, spec, pool, *, initial=False):
    """Read independent evidence together, before and after all access probes."""
    bucket = spec["name"]
    url = STORAGE + "/" + bucket

    def version(area):
        result = cloud.call(_folder(bucket, area) + _POLICY)
        actual = set()
        for binding in result.get("bindings", []):
            if binding.keys() != {"role", "members"} or not binding["members"]:
                raise ValueError("Expected unconditional managed folder bindings")
            actual.update((binding["role"], member) for member in binding["members"])
        if actual != _bindings(cloud, policy, area) or not result.get("etag"):
            raise ValueError(f"Check runtime managed folder access on {area}/")
        return result["etag"]

    project_iam = pool.submit(_project, cloud, policy, pool)
    metadata = pool.submit(cloud.call, url, missing=initial)
    binding = pool.submit(cloud.call, url + _POLICY)
    number = pool.submit(project.project_number, cloud)
    inventory = pool.submit(_inventory, cloud, bucket)
    versions = pool.map(version, AREAS)
    owner = number.result()
    cache_storage.reviewed_parent(cloud, policy, owner)
    info = metadata.result()
    if initial and info is None:
        return None
    scope_matches, private = cache_storage.verify_bucket(info, owner, spec)
    iam = binding.result()
    # GCS sometimes omits an empty bindings field. Only accept a response
    # tied to the requested bucket in that case.
    if "bindings" not in iam and (
        iam.get("kind") != "storage#policy"
        or iam.get("resourceId") != f"projects/_/buckets/{bucket}"
    ):
        raise ValueError("Missing runtime bucket policy evidence")
    allowed = iam.get("bindings", []) == []
    if not iam.get("etag") or not allowed:
        raise ValueError("Expected an empty managed bucket policy")
    if not info.get("metageneration"):
        raise ValueError("Missing runtime bucket metadata generation")
    project_iam.result()
    versions = (
        info["metageneration"],
        iam["etag"],
        inventory.result(),
        tuple(versions),
    )
    return versions, (scope_matches, private, allowed)


def _permissions(client, resource, requested):
    query = urlencode({"permissions": sorted(requested)}, doseq=True)
    result = client.call(resource + "/iam/testPermissions?" + query)
    granted = result.get("permissions", [])
    if (
        result.get("kind") != "storage#testIamPermissionsResponse"
        or not isinstance(granted, list)
        or not set(granted) <= requested
    ):
        raise ValueError("Invalid runtime access probe result")
    return set(granted)


def _probe(client, bucket, area):
    """Deny administrative rights separately from the object permission matrix."""
    if area is None:
        admin = {
            "storage.buckets.setIamPolicy",
            "storage.buckets.update",
            "storage.buckets.delete",
        }
        if _permissions(client, STORAGE + "/" + bucket, admin):
            raise ValueError("Runtime service account can administer the bucket")
        return set()
    admin = {"storage.managedFolders.setIamPolicy", "storage.managedFolders.delete"}
    permissions = _permissions(client, _folder(bucket, area), _PERMISSIONS | admin)
    if permissions & admin:
        raise ValueError("Runtime service account can administer managed folders")
    return {p.removeprefix("storage.objects.") for p in permissions}


def ensure(cloud, policy, spec, *, create, authorized=None):
    """Batch independent requests within each phase. Never reuse old evidence."""
    bucket = spec["name"]
    # One launcher probe and all combinations of principals and resources.
    with ThreadPoolExecutor(max_workers=1 + len(ROLES) * (1 + len(AREAS))) as pool:
        before = _snapshot(cloud, policy, spec, pool, initial=True)
        if before is None:
            if create:
                raise ValueError(
                    "Ask an administrator to prepare the managed runtime folders"
                )
            return None
        control = pool.submit(
            _permissions, cloud, _folder(bucket, "control"), _PERMISSIONS
        )
        clients = {
            role: pool.submit(Principal, cloud, getattr(policy, role)) for role in ROLES
        }
        probes = {
            (role, area): pool.submit(_probe, client.result(), bucket, area)
            for role, client in clients.items()
            for area in (None, *AREAS)
        }
        if control.result() != _PERMISSIONS:
            raise ValueError("Launcher cannot manage runtime control records")
        grants = {
            (role, area, operation)
            for (role, area), probe in probes.items()
            for operation in probe.result()
        }
        _, boundary = before
        if not cache_storage.authorize(*boundary, grants):
            raise ValueError(
                f"Ask an administrator to check runtime access on gs://{bucket}"
            )
        if authorized is not None:
            authorized(bucket)
        if before != _snapshot(cloud, policy, spec, pool):
            raise ValueError("Managed folders changed during verification")
        return bucket
