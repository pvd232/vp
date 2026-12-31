"""Interpret committed build inputs identically on launchers and private workers."""

import hashlib
import json
import re
import subprocess
import tomllib
from pathlib import Path


def git(repo, *args):
    return subprocess.check_output(["git", "--no-replace-objects", "-C", repo, *args])


def fingerprint(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True).encode()).hexdigest()


def archive_suffix(layer):
    # The tools archive must be readable before zstd is available.
    return ".tar.gz" if layer == "tools" else ".tar.zst"


def identity(metadata):
    """Validate Lean targets and the optional adjacent checkout before building."""
    tool = metadata.get("tool", {})
    config = tool.get("vp", {})
    dep = tool.get("uv", {}).get("sources", {}).get("viper-provenance", {})
    adjacent = isinstance(dep, dict) and dep.get("path") == "../viper"
    targets = {k: config.get(k, []) for k in ("lean-targets", "viper-lean-targets")}
    for key, items in targets.items():
        if not isinstance(items, list) or any(
            not isinstance(t, str) or not re.fullmatch(r"[A-Za-z][A-Za-z0-9_.]*", t)
            for t in items
        ):
            raise ValueError(f"Invalid Lake targets in {key}")
    pin = config.get("viper-revision") if adjacent else None
    if adjacent and (not isinstance(pin, str) or not re.fullmatch("[0-9a-f]{40}", pin)):
        raise ValueError("Expected a pinned VIPER revision")
    if targets["viper-lean-targets"] and not adjacent:
        raise ValueError("VIPER Lean targets require the pinned adjacent checkout")
    return {"viper_revision": pin, **targets}


def current_identity(root):
    metadata = tomllib.loads(git(root, "show", "HEAD:pyproject.toml").decode())
    actual = identity(metadata)
    if actual["viper_revision"] and (
        git(root.parent / "viper", "rev-parse", "HEAD").decode().strip()
        != actual["viper_revision"]
    ):
        raise ValueError("VIPER checkout differs from its pin")
    return actual


def builds(root, expected):
    return [
        (repo / "lean", expected[key], name)
        for repo, key, name in (
            (root.parent / "viper", "viper-lean-targets", "viper-lake"),
            (root, "lean-targets", "project-lake"),
        )
        if expected[key]
    ]


def lake_build(directory, targets):
    """Never compile or repair a missing dependency on a worker."""
    print(
        f"VP_STAGE Checking cached Lean targets · {directory.parent.name}", flush=True
    )
    subprocess.run(
        [Path.home() / ".elan/bin/lake", "--no-build", "build", *targets],
        cwd=directory,
        check=True,
    )
