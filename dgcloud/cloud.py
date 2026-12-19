"""Google API client scoped to one resolved dgcloud configuration."""

import json
import os
import ssl
import subprocess
import time
import urllib.error
import urllib.request
from pathlib import Path
from urllib.parse import urlencode

from . import config, progress


def error_message(error, fallback="Cloud operation failed"):
    """Keep provider diagnostics on one line without dumping the response body."""
    if isinstance(error, dict):
        if error.get("errors") and isinstance(error["errors"], list):
            fallback = error_message(error["errors"][0], fallback)
        error = error.get("message") or error.get("code") or fallback
    if isinstance(error, str) and error.strip():
        return " ".join(error.split())[:500]
    return fallback


class ApiError(RuntimeError):
    def __init__(self, status, message):
        self.status = status
        super().__init__(f"Google API {status}: {message}")


def instances(cloud, label, value, fields):
    """Collect every page of a label-filtered Compute Engine inventory."""
    params = {
        "filter": f'labels.{label} = "{value}"',
        "fields": (
            "nextPageToken,unreachables,warning/code,"
            f"items/*(warning/code,instances({fields}))"
        ),
    }
    result = []
    tokens = set()
    while True:
        try:
            page = cloud.call("/aggregated/instances?" + urlencode(params))
        except ApiError as error:
            if error.status == 403:
                hint = f"Check compute.instances.list for {cloud.account} in {cloud.project}."
                if cloud.account == cloud.service_account:
                    hint += f" Ask an administrator to run vp init --admin --gcp {cloud.project}."
                raise RuntimeError(f"{hint} {error}") from error
            raise
        zones = page.get("items", {}).values()
        if page.get("unreachables") or any(
            item.get("warning", {}).get("code") not in (None, "NO_RESULTS_ON_PAGE")
            for item in (page, *zones)
        ):
            raise ValueError(
                f"Incomplete VM inventory for {cloud.project}. Retry the request."
            )
        for zone in zones:
            result.extend(zone.get("instances", []))
        token = page.get("nextPageToken")
        if not token:
            return result
        if token in tokens:
            raise ValueError("Repeated VM inventory page. Retry the request.")
        tokens.add(token)
        params["pageToken"] = token


class Cloud:
    """Use resolved credentials for Compute, Workflows and billing requests."""

    def __init__(self, settings=None):
        self.settings = config.resolve() if settings is None else settings
        self.project = self.settings.project
        self.account = self.settings.account
        if not self.project or not self.account:
            raise ValueError("Configure a Google Cloud project and account")
        self.service_account = self.settings.service_account
        self.compute = (
            f"https://compute.googleapis.com/compute/v1/projects/{self.project}"
        )
        self.workflow = (
            f"projects/{self.project}/locations/{self.settings.workflow_region}"
            "/workflows/allocate-nat-cleanup"
        )
        cert = Path("/etc/ssl/cert.pem")
        self.context = ssl.create_default_context(
            cafile=str(cert)
            if cert.exists() and not os.environ.get("SSL_CERT_FILE")
            else None
        )
        self.refresh()

    def refresh(self):
        self.token = subprocess.check_output(
            [
                "gcloud",
                "auth",
                "print-access-token",
                "--account=" + self.account,
                "--project=" + self.project,
            ],
            text=True,
            stdin=subprocess.DEVNULL,
            env={**os.environ, "CLOUDSDK_CORE_DISABLE_PROMPTS": "1"},
            timeout=60,
        ).strip()

    def call(self, path, method="GET", body=None, *, missing=False):
        """Send a project-relative Compute request or an absolute API request."""
        url = path if path.startswith("https://") else self.compute + path
        data = json.dumps(body).encode() if body is not None else None
        for attempt in range(3):
            request = urllib.request.Request(
                url,
                method=method,
                data=data,
                headers={
                    "Content-Type": "application/json",
                    "Authorization": "Bearer " + self.token,
                },
            )
            # User tokens otherwise draw from the CLI's shared quota even when
            # the Resource Manager URL already names the selected project.
            billing = url.startswith("https://cloudbilling.googleapis.com/")
            project = f"https://cloudresourcemanager.googleapis.com/v1/projects/{self.project}"
            project_read = (method == "GET" and url == project) or (
                method == "POST" and url == project + ":testIamPermissions"
            )
            if (billing or project_read) and self.account != self.service_account:
                request.add_header("X-Goog-User-Project", self.project)
            try:
                with urllib.request.urlopen(
                    request, context=self.context, timeout=30
                ) as response:
                    if response.status == 204:
                        return None
                    return json.load(response)
            except urllib.error.HTTPError as exc:
                with exc:
                    if billing and exc.code == 429:
                        raise ApiError(
                            429, "Cloud Billing rate limit reached."
                        ) from None
                    if exc.code == 404 and missing:
                        return None
                    if exc.code == 401 and not attempt:
                        self.refresh()
                        continue
                    if (
                        method != "GET"
                        or exc.code not in (429, 500, 502, 503, 504)
                        or attempt == 2
                    ):
                        try:
                            payload = json.load(exc)
                        except (ValueError, OSError):
                            payload = {}
                        error = (
                            payload.get("error", payload)
                            if isinstance(payload, dict)
                            else {}
                        )
                        raise ApiError(
                            exc.code, error_message(error, exc.reason)
                        ) from None
            except (TimeoutError, urllib.error.URLError):
                if method != "GET" or attempt == 2:
                    raise
            time.sleep(2**attempt)

    def wait(self, scope, operation, *, queue_seconds=0):
        """Only poll the returned operation. Never issue a second insert on timeout."""
        deadline = time.monotonic() + 600 + queue_seconds
        while operation["status"] != "DONE":
            state = operation["status"].lower()
            percent = operation.get("progress")
            if isinstance(percent, int) and 0 < percent < 100:
                state += f" · {percent}%"
            progress.detail(state)
            if time.monotonic() >= deadline:
                raise TimeoutError(
                    f"Unresolved operation {scope}/operations/{operation['name']}"
                )
            time.sleep(10 if queue_seconds else 2)
            operation = self.call(f"{scope}/operations/{operation['name']}")
        return operation
