"""Optional VIPER setup for a working tree. Only explicit apply can write."""

import hashlib
import os
import re
import subprocess
import tomllib
from pathlib import Path

from . import buckets, project
from .environment import viper_settings

_ERRORS = (OSError, RuntimeError, ValueError, KeyError, TypeError, AttributeError)


def _finding(name, status, detail, fix=""):
    """Build a CLI diagnostic with a stable set of fields."""
    return {"name": name, "status": status, "detail": detail, "fix": fix}


def _defaults(repo, project_id):
    """Derive stable GCS and VIPER names without embedding local paths."""
    slug = re.sub("[^a-z0-9]+", "-", repo.name.lower()).strip("-") or "repo"
    digest = hashlib.sha256(f"{project_id}/{repo.name}".encode()).hexdigest()[:12]
    bucket = f"viper-{slug[:40]}-{digest}"
    owner = project_id.replace("-", "_")
    workspace = slug.replace("-", "_")
    if workspace[0].isdigit():
        workspace = "repo_" + workspace
    return (
        "[workspace]\nschema_version = 2\n\n"
        f'[storage]\ndestination = "viper://{owner}/{workspace}"\noffload = false\n\n'
        f'[viper_cloud]\nprovider = "gcs"\nbucket = "{bucket}"\nprefix = "viper"\n'
    )


def _head_config(repo):
    """Read the committed configuration without contacting the Git remote."""
    try:
        result = subprocess.run(
            ["git", "--no-replace-objects", "show", "HEAD:viper.toml"],
            cwd=repo,
            env=dict(os.environ, GIT_ALLOW_PROTOCOL="", GIT_NO_LAZY_FETCH="1"),
            stdin=subprocess.DEVNULL,
            capture_output=True,
            timeout=5,
            check=False,
        )
        return result.stdout if result.returncode == 0 else None
    except (OSError, subprocess.TimeoutExpired):
        return None


def _recovery(committed, source):
    """Separate the handoff to Git from a live recovery test."""
    if committed != source.encode():
        return _finding(
            "VIPER recovery",
            "warning",
            "viper.toml differs from HEAD."
            if committed is not None
            else "The current viper.toml is unverified in HEAD.",
            "Commit the intended viper.toml before launch and run vp doctor viper.",
        )
    return _finding(
        "VIPER recovery",
        "warning",
        "viper.toml matches HEAD. Recovery upload and readback remain unverified.",
        "Run vp save --plan on the worker to preview, then vp save to verify an upload.",
    )


def _access(cloud, url):
    """Test effective caller permissions only for the worker itself."""
    fix = "Run vp doctor viper in the checkout on the worker."
    try:
        worker = cloud.service_account
        if worker and cloud.account == worker:
            missing = project.missing_permissions(cloud, url)
            if missing:
                return _finding(
                    "VIPER worker",
                    "error",
                    "Missing " + ", ".join(missing),
                    "Ask an administrator for the missing bucket permissions. " + fix,
                )
            return _finding(
                "VIPER worker",
                "ok",
                "IAM confirms bucket metadata access and permission to read, list and create objects.",
            )
        if worker:
            policy = cloud.call(url + "/iam?optionsRequestedPolicyVersion=3")
            roles = sorted(
                {
                    b["role"]
                    for b in policy.get("bindings", [])
                    if "condition" not in b
                    and f"serviceAccount:{worker}" in b.get("members", [])
                }
            )
            detail = "Direct worker roles · " + (", ".join(roles) or "none visible")
        else:
            detail = "Worker identity unavailable"
    except _ERRORS:
        detail = "Worker permission check unavailable"
    return _finding(
        "VIPER worker", "warning", detail + ". Effective access unverified.", fix
    )


def inspect(repo: Path, cloud) -> list[dict]:
    """Inspect optional working-tree settings and bucket access using reads only."""
    return _run(repo, cloud, opt_in=False, apply=False)


def initialize(repo: Path, cloud, *, apply=False) -> list[dict]:
    """Plan VIPER opt-in or provision missing resources without replacing files."""
    return _run(repo, cloud, opt_in=True, apply=apply is True)


def _run(repo, cloud, *, opt_in, apply):
    """Verify ownership and privacy before publishing a new configuration."""
    findings = []
    stage = "VIPER config"
    fix = "Review viper.toml and run vp doctor viper."
    try:
        repo = repo.resolve(strict=True)
        path = repo / "viper.toml"
        if (
            not repo.is_dir()
            or path.is_symlink()
            or (path.exists() and not path.is_file())
        ):
            raise ValueError(
                "Expected a repository directory and regular viper.toml file"
            )
        new = not path.exists()
        committed = _head_config(repo)
        if new and committed is not None:
            return [
                _finding(
                    stage,
                    "warning",
                    "HEAD contains viper.toml, but the working tree is missing it.",
                    "Review git show HEAD:viper.toml before configuring a new destination.",
                )
            ]
        if new and not opt_in:
            return [_finding(stage, "ok", "VIPER is optional. No viper.toml present.")]
        if opt_in and not (repo / ".git").exists():
            raise ValueError("Run vp init --viper from a Git checkout")
        if new and not re.fullmatch("[a-z][a-z0-9-]{4,28}[a-z0-9]", cloud.project):
            raise ValueError("Invalid cloud project ID")
        source = (
            _defaults(repo, cloud.project) if new else path.read_text(encoding="utf-8")
        )
        name, prefix, destination = viper_settings(tomllib.loads(source))
        if name is None:
            return [
                _finding(
                    stage,
                    "warning",
                    "Local storage only. Cloud recovery unavailable.",
                    "Configure GCS in viper.toml and run vp doctor viper.",
                )
            ]
        # Keep the local TOML intact when this checkout belongs to another project.
        if committed is not None:
            active = buckets.select(
                cloud, viper_settings(tomllib.loads(committed.decode()))[0]
            )
            if active != name:
                findings.append(
                    _finding(
                        "VIPER local config",
                        "warning",
                        f"Local gs://{name} differs from the launch destination.",
                    )
                )
                name = active
        detail = f"{destination} · gs://{name}/{prefix}"
        if not new:
            findings.append(_finding(stage, "ok", detail))
        elif not apply:
            findings.append(
                _finding(
                    stage,
                    "warning",
                    "Would create viper.toml for " + detail,
                    "Run vp init --viper to apply.",
                )
            )
        stage = "VIPER bucket"
        fix = "Check bucket ownership, uniform access and public access prevention. Run vp doctor viper."
        url = f"{project.STORAGE}/{name}"
        if apply:
            if committed is not None and name == buckets.default(cloud):
                buckets.ensure(cloud, name)
            else:
                project.bucket(cloud, name)
        else:
            info = cloud.call(url, missing=True)
            if info is None:
                action = "Would create private bucket" if opt_in else "Missing"
                findings.append(
                    _finding(
                        stage,
                        "warning",
                        f"{action} gs://{name}",
                        "Run vp init --viper to create the bucket.",
                    )
                )
                return findings
            project.verify_bucket(name, info, project.project_number(cloud))
        findings.append(
            _finding(
                stage,
                "ok",
                f"Verified ownership, uniform access and public access prevention for gs://{name}",
            )
        )
        if new and apply:
            stage = "VIPER config"
            fix = (
                "Check viper.toml and checkout write access. Run vp doctor viper."
            )
            with path.open("x", encoding="utf-8") as output:
                output.write(source)
            findings.append(_finding(stage, "ok", "Created viper.toml for " + detail))
        findings.append(_access(cloud, url))
        if not new or apply:
            findings.append(_recovery(committed, source))
    except project.ProjectIdentityError as exc:
        fix = (
            "Check the attached service account and VM project. Run vp doctor viper."
            if cloud.account == cloud.service_account
            else f"Check project access with gcloud projects describe {cloud.project}."
        )
        findings.append(_finding("VIPER project", "error", str(exc), fix))
    except _ERRORS as exc:
        findings.append(_finding(stage, "error", " ".join(str(exc).split())[:500], fix))
    return findings
