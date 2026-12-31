"""Regional Cloud Build transport for a single, lease-owned cache fill."""

import re
from functools import cached_property
from urllib.parse import urlencode

from . import config, project

_ENDPOINT = "https://cloudbuild.googleapis.com/v1/"
_BUILD_ID = r"[a-f0-9]{8}-(?:[a-f0-9]{4}-){3}[a-f0-9]{12}"
_STEP_OUTPUTS = {"status", "timing", "pullTiming", "exitCode", "results"}


def _tag(token):
    if not isinstance(token, str) or not re.fullmatch("[a-f0-9]{32}", token):
        raise ValueError("Invalid cache fill token")
    return "vp-cache-" + token


def _check_id(value):
    if not isinstance(value, str) or not re.fullmatch(_BUILD_ID, value):
        raise ValueError("Invalid Cloud Build ID")
    return value


def _verify_recipe(build, expected):
    """A matching tag is discovery evidence only. Compare executable inputs too."""
    steps = build.get("steps")
    if not isinstance(steps, list) or not all(isinstance(step, dict) for step in steps):
        raise ValueError("Invalid Cloud Build steps")
    steps = [
        {k: v for k, v in step.items() if k not in _STEP_OUTPUTS} for step in steps
    ]
    if (
        steps != expected["steps"]
        or build.get("availableSecrets") != expected.get("availableSecrets")
        # The regional API returns an empty pool for the default worker pool.
        or build.get("options")
        not in (expected["options"], dict(expected["options"], pool={}))
        or build.get("timeout") != expected["timeout"]
        or any(
            build.get(field)
            for field in (
                "source",
                "substitutions",
                "secrets",
                "images",
                "artifacts",
                "buildTriggerId",
                "logsBucket",
                "dependencies",
            )
        )
    ):
        raise ValueError("Cloud Build does not match the requested cache recipe")


class Builds:
    """The administrator-approved builder is independent of the launcher and worker."""

    def __init__(self, cloud, region, *, builder):
        config._validate("project", cloud.project, config._PROJECT)
        config._validate("region", region, r"[a-z]+(?:-[a-z]+)+[0-9]+")
        account = (
            rf"{config._PROJECT}@{re.escape(cloud.project)}\.iam\.gserviceaccount\.com"
        )
        config._validate("cache builder", builder, account)
        if builder in (cloud.account.lower(), cloud.service_account.lower()):
            raise ValueError("Use a separate cache builder service account")
        self.cloud = cloud
        self.region = region
        self.account = f"projects/{cloud.project}/serviceAccounts/{builder}"
        self.url = f"{_ENDPOINT}projects/{cloud.project}/locations/{region}/builds"

    @cached_property
    def _project_number(self):
        """Resolve a numeric project alias only once across all build polls."""
        return project.project_number(self.cloud)

    def _identity(self, build, tag):
        if not isinstance(build, dict) or not build.get("id"):
            raise ValueError("Missing Cloud Build identity")
        ident = _check_id(build.get("id"))
        if (
            build.get("projectId") != self.cloud.project
            or build.get("tags") != [tag]
            or build.get("serviceAccount") != self.account
        ):
            raise ValueError("Unexpected Cloud Build project, tag or builder")
        # Some provider responses use the numeric project in the resource name.
        name = build.get("name", "")
        suffix = f"/locations/{self.region}/builds/{ident}"
        if name == "projects/" + self.cloud.project + suffix:
            return ident
        if (
            not isinstance(name, str)
            or not re.fullmatch(r"projects/[0-9]+" + suffix, name)
            or name != "projects/" + self._project_number + suffix
        ):
            raise ValueError("Unexpected regional Cloud Build resource")
        return ident

    def submit(self, token, body):
        """Submit once. The caller reconciles ambiguous transport failures by tag."""
        tag = _tag(token)
        # cache_recipe owns the step and Secret Manager formats. Keep unrelated
        # Cloud Build inputs (caller tags, inline secrets, triggers) out of this POST.
        fields = {"serviceAccount", "steps", "timeout", "options", "availableSecrets"}
        if (
            body.get("serviceAccount") != self.account
            or body.get("options") != {"logging": "NONE"}
            or body.keys() - fields
        ):
            raise ValueError("Unexpected cache builder or build fields")
        operation = self.cloud.call(self.url, "POST", {**body, "tags": [tag]})
        if (
            not isinstance(operation, dict)
            or operation.get("error")
            or not isinstance(operation.get("metadata"), dict)
        ):
            raise ValueError("Unconfirmed Cloud Build submission")
        return self._identity(operation["metadata"].get("build"), tag)

    def find(self, token):
        """Require a unique ID across the entire regional result, even on retry."""
        tag = _tag(token)
        query = {"filter": f'tags="{tag}"'}
        pages = set()
        found = None
        while True:
            page = self.cloud.call(self.url + "?" + urlencode(query))
            if (
                not isinstance(page, dict)
                or page.get("error")
                or not isinstance(page.get("builds", []), list)
            ):
                raise ValueError("Invalid Cloud Build listing")
            for build in page.get("builds", []):
                ident = self._identity(build, tag)
                if found is not None and found != ident:
                    raise ValueError("Multiple Cloud Builds have this cache fill token")
                found = ident
            page_token = page.get("nextPageToken", "")
            if page_token == "":
                return found
            if not isinstance(page_token, str) or page_token in pages:
                raise ValueError("Invalid Cloud Build pagination")
            pages.add(page_token)
            query["pageToken"] = page_token

    def get(self, build_id, token, *, expected):
        """Verify the original recipe on every poll, including recovered builds."""
        tag = _tag(token)
        build = self.cloud.call(self.url + "/" + _check_id(build_id))
        if (
            self._identity(build, tag) != build_id
            or expected.get("serviceAccount") != self.account
        ):
            raise ValueError("Unexpected Cloud Build ID or builder")
        _verify_recipe(build, expected)
        return build
