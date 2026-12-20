"""Scope workers and recovery to a Google Cloud project and launch principal."""

import hashlib
import re

from . import metadata


def owner_id(cloud):
    """Inherit the launch principal only on a verified, attached vp worker."""
    if not cloud.project or not cloud.account:
        raise ValueError("Configure a Google Cloud project and account")
    account = cloud.account.lower()
    if account != cloud.service_account:
        key = f"{cloud.project}\0{account}".encode()
        return hashlib.sha256(key).hexdigest()[:32]

    # Different users may share a service account. Never use that account itself
    # as the owner, or a value supplied by a checkout on the worker.
    try:
        metadata.worker_project_number(cloud)
        owner, _ = metadata.read("instance/attributes/vp-owner")
    except OSError as error:
        raise RuntimeError("Cannot verify this worker's launch owner.") from error
    if not re.fullmatch("[0-9a-f]{32}", owner):
        raise RuntimeError("Invalid vp worker owner.")
    return owner


def attribute(vm, key):
    """Read an instance metadata attribute by its exact key."""
    items = (vm.get("metadata") or {}).get("items") or []
    values = [item.get("value") for item in items if item.get("key") == key]
    if len(values) > 1:
        raise RuntimeError("Ambiguous worker metadata. Check the instance identity.")
    return values[0] if values else None


def owns(vm, owner):
    """Require the discovery label to agree with the identity used on the worker."""
    return (vm.get("labels") or {}).get("vp-owner") == owner and attribute(
        vm, "vp-owner"
    ) == owner
