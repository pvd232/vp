"""Produce a source-free Cloud Build request for one immutable cache candidate."""

import base64
import json
import re
import tomllib
from pathlib import Path

from . import git_access, runtime, runtime_inputs, worker
from .environment import CACHE_PREFIX
from .scripts import cache_tools


def _repository(origin, revision):
    slug = git_access._github_slug(origin)
    if not slug or not re.fullmatch("[a-f0-9]{40}", revision):
        raise ValueError(
            "Push the selected commit to an accessible GitHub repository first"
        )
    return {"repository": slug, "revision": revision}


def _inputs(source, layer):
    if layer not in {"source", "python", "lean/project-lake", "lean/viper-lake"}:
        raise ValueError("Unsupported runtime layer")
    inputs = {"layer": layer, "source": _repository(source.origin, source.revision)}
    metadata = tomllib.loads(source.manifests["pyproject.toml"].decode())
    sibling = worker.adjacent_viper(source)
    if sibling:
        inputs["viper"] = _repository(*sibling)
    if layer.startswith("lean/"):
        name = "viper-lean-targets" if layer == "lean/viper-lake" else "lean-targets"
        targets = metadata.get("tool", {}).get("vp", {}).get(name)
        if (
            not isinstance(targets, list)
            or not targets
            or any(
                not isinstance(t, str) or not re.fullmatch(r"[A-Za-z][A-Za-z0-9_.]*", t)
                for t in targets
            )
            or name == "viper-lean-targets"
            and not sibling
        ):
            raise ValueError("Missing pinned Lean checkout or invalid Lake targets")
        inputs["targets"] = targets
    if layer == "python":
        lock = tomllib.loads(source.manifests["uv.lock"].decode())
        runtime._locked_sources(lock, sibling, metadata)
        # Pre-fetch a private same-owner VIPER pin. No other dependency can
        # cause the credential-bearing step to read another repository.
        owner = inputs["source"]["repository"].split("/")[0]
        for package in lock["package"]:
            url = package["source"].get("git")
            if package["name"] != "viper-provenance" or not url:
                continue
            origin = url.split("?")[0]
            if origin == f"https://github.com/{owner}/viper.git" and not sibling:
                inputs["viper"] = _repository(origin, url.split("#")[-1])
                inputs["viper_git"] = origin
    return inputs


def recipe(
    source, layer, bucket, object_name, *, service_account, image, github_secret=None
):
    """Use administrator-selected infrastructure, never checkout-provided commands."""
    if not re.fullmatch(
        r"projects/[a-z0-9-]+/serviceAccounts/[a-z0-9-]+@[a-z0-9-]+\.iam\.gserviceaccount\.com",
        service_account,
    ):
        raise ValueError("Expected the approved builder service account resource")
    if not re.fullmatch(
        r"[a-z0-9][a-z0-9.-]*/[a-z0-9_./-]+@sha256:[a-f0-9]{64}", image
    ):
        raise ValueError("Pin the approved Linux builder image by digest")
    suffix = runtime_inputs.archive_suffix(layer)
    if not re.fullmatch(CACHE_PREFIX + "[0-9a-f]{40}", bucket) or not re.fullmatch(
        r"candidate/[0-9a-f]{32}" + re.escape(suffix), object_name
    ):
        raise ValueError("Expected a candidate object")
    # Bootstrap tools come exclusively from the trusted runner. Encode the
    # script so Cloud Build never interprets its shell variables.
    tools = layer == "tools"
    if tools:
        script = base64.b64encode(Path(cache_tools.__file__).read_bytes()).decode()
        inputs = {}
    else:
        inputs = dict(_inputs(source, layer), image=image)
    steps = []
    for name in ("fetch", "build", "verify", "publish"):
        if tools and name != "publish":
            if name == "fetch":
                args = [
                    "-I",
                    "-c",
                    "import base64,sys;open('tools.py','xb').write(base64.b64decode(sys.argv[1]))",
                    script,
                ]
            else:
                args = ["-I", "tools.py", name]
            steps.append(
                {"id": name, "name": image, "entrypoint": "python3", "args": args}
            )
            continue
        payload = (
            {"bucket": bucket, "object": object_name} if name == "publish" else inputs
        )
        steps.append(
            {
                "id": name,
                "name": image,
                "entrypoint": "python3",
                "args": [
                    "-I",
                    "/opt/vp/cache_builder.py",
                    name,
                    json.dumps(payload, sort_keys=True),
                ],
            }
        )
        # The default Cloud Build Docker daemon advertises API 1.41.
        # Recent Ubuntu clients otherwise request a newer wire version.
        if name in ("build", "verify"):
            steps[-1]["env"] = ["DOCKER_API_VERSION=1.41"]
    body = {
        "steps": steps,
        "serviceAccount": service_account,
        "timeout": "3600s",
        "options": {"logging": "NONE"},
    }
    if github_secret is not None and not tools:
        if not re.fullmatch(
            r"projects/[a-z0-9-]+/secrets/[A-Za-z0-9_-]+/versions/[1-9][0-9]*",
            github_secret,
        ):
            raise ValueError("Pin a repository-scoped GitHub token version")
        steps[0]["secretEnv"] = ["VP_TOKEN"]
        body["availableSecrets"] = {
            "secretManager": [{"versionName": github_secret, "env": "VP_TOKEN"}]
        }
    return body
