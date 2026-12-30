"""Check regional isolation as the attached GPU identity before checkout."""

import http.client
import json
import re
import sys
from contextlib import closing


def request(connection, method, path, headers, body=None):
    with closing(connection):
        connection.request(method, path, body=body, headers=headers)
        with connection.getresponse() as response:
            if response.status != 200:
                raise RuntimeError(f"{connection.host} returned HTTP {response.status}")
            return json.load(response)


def check(cpu, secret):
    # The CPU belongs to the launch project. The secret may use a project number.
    match = re.fullmatch(
        r"(projects/([a-z][a-z0-9-]+))/serviceAccounts/[a-z0-9-]+%40\2\.iam\.gserviceaccount\.com",
        cpu,
    )
    if not match or not re.fullmatch(
        r"projects/[a-z0-9-]+/secrets/[A-Za-z0-9_-]+", secret
    ):
        raise ValueError("Invalid regional IAM resources")

    credentials = request(
        http.client.HTTPConnection("metadata.google.internal", timeout=5),
        "GET",
        "/computeMetadata/v1/instance/service-accounts/default/token",
        {"Metadata-Flavor": "Google"},
    )
    token = credentials.get("access_token") if isinstance(credentials, dict) else None
    if not isinstance(token, str) or not token.strip():
        raise RuntimeError("Missing GPU metadata token")

    def deny(service, resource, *permissions):
        result = request(
            http.client.HTTPSConnection(service + ".googleapis.com", timeout=15),
            "POST",
            f"/v1/{resource}:testIamPermissions",
            {"Authorization": "Bearer " + token, "Content-Type": "application/json"},
            json.dumps({"permissions": permissions}),
        )
        # Google omits an empty repeated field in protobuf JSON.
        if result != {} and result != {"permissions": []}:
            raise RuntimeError(f"GPU isolation check failed for {service}")

    deny("cloudresourcemanager", match[1], "resourcemanager.projects.setIamPolicy")
    deny(
        "secretmanager",
        secret,
        "secretmanager.versions.access",
        "secretmanager.secrets.setIamPolicy",
    )
    deny(
        "iam",
        cpu,
        "iam.serviceAccounts.actAs",
        "iam.serviceAccounts.getAccessToken",
        "iam.serviceAccounts.signBlob",
        "iam.serviceAccounts.signJwt",
        "iam.serviceAccounts.setIamPolicy",
        "iam.serviceAccountKeys.create",
    )


if __name__ == "__main__":
    try:
        check(*sys.argv[1:])
    except (OSError, http.client.HTTPException, ValueError):
        sys.exit("Could not verify GPU IAM isolation")
    except RuntimeError as error:
        sys.exit(str(error))
