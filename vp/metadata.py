"""Verify worker identity directly against the attached Compute Engine instance."""

import urllib.request

METADATA = "http://metadata.google.internal/computeMetadata/v1/"
OPENER = urllib.request.build_opener(urllib.request.ProxyHandler({}))


def read(path):
    """Read a value and its change token directly from the VM metadata server."""
    request = urllib.request.Request(
        METADATA + path, headers={"Metadata-Flavor": "Google"}
    )
    with OPENER.open(
        request, timeout=65 if path.startswith("instance/preempted") else 5
    ) as response:
        return response.read().decode().strip(), response.headers.get("ETag")


def worker_project_number(cloud):
    """Trust a numeric project ID only for the selected project and attached account."""
    if (
        not cloud.service_account
        or cloud.account != cloud.service_account
        or cloud.service_account != read("instance/service-accounts/default/email")[0]
        or cloud.project != read("project/project-id")[0]
    ):
        raise RuntimeError("Expected the VM project and attached service account")
    number = read("project/numeric-project-id")[0]
    if not number.isascii() or not number.isdecimal():
        raise ValueError("Invalid numeric project ID from VM metadata")
    return number
