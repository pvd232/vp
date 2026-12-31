"""Resolve optional placement estimates from the same commit VP launches."""

import hashlib
import json
import re
import subprocess
import tomllib

from .costs import Workload
from .environment import viper_settings


def _inventory(source, path, selectors, bucket):
    if (
        not isinstance(path, str)
        or not re.fullmatch(r"[\w./-]+", path)
        or any(p in ("", ".", "..") for p in path.split("/"))
        or not isinstance(bucket, str)
        or not re.fullmatch(r"[a-z0-9._-]+", bucket)
        or not isinstance(selectors, list)
        or not selectors
    ):
        raise ValueError("Invalid VP input manifest, bucket or paths")
    git = ["git", "--no-replace-objects", "-C", source.bundle.parent / "source"]
    entry = subprocess.check_output(
        [*git, "ls-tree", "-l", source.revision, "--", path]
    ).split()
    if (
        len(entry) != 5
        or entry[0] not in (b"100644", b"100755")
        or int(entry[3]) > 8 * 1024**2
    ):
        raise ValueError("Expected one regular VP input manifest up to 8 MiB")
    raw = subprocess.check_output([*git, "cat-file", "blob", entry[2]])
    manifest = json.loads(raw)
    sizes = {}
    prefix = f"gs://{bucket}/"
    for selector in selectors:
        if not isinstance(selector, str) or not selector:
            raise ValueError("Expected a dotted VP input path")
        nodes = [manifest]
        for field in selector.split("."):
            children = []
            for node in nodes:
                if (
                    not isinstance(node, dict)
                    or not node
                    or (field != "*" and field not in node)
                ):
                    raise ValueError(f"Missing VP input path {selector}")
                children.extend(node.values() if field == "*" else [node[field]])
            nodes = children
        for item in nodes:
            if not isinstance(item, dict) or not item:
                raise ValueError(f"Expected a file record at {selector}")
            uri, size = item.get("remote_path"), item.get("bytes")
            if (
                not isinstance(uri, str)
                or not uri.startswith(prefix)
                or uri == prefix
                or type(size) is not int
                or size < 0
                or sizes.setdefault(uri, size) != size
            ):
                raise ValueError(f"Invalid or conflicting VP file at {selector}")
    return sum(sizes.values()), hashlib.sha256(raw).hexdigest()


def input_identity(source):
    """Bind input pins and cost inventory to the commit, excluding price settings."""
    project = tomllib.loads(source.manifests["pyproject.toml"].decode())
    vp = project.get("tool", {}).get("vp", {})
    pins = vp.get("inputs", {})
    if not isinstance(pins, dict) or any(
        not name or not isinstance(digest, str) or not re.fullmatch("[0-9a-f]{64}", digest)
        for name, digest in pins.items()
    ):
        raise ValueError("Invalid pinned VIPER input")
    identity = {}
    if pins:
        settings = tomllib.loads((source.viper_manifest or b"").decode())
        bucket, prefix, destination = viper_settings(settings)
        if not bucket or destination == "local":
            raise ValueError("Pinned inputs require a committed VIPER cloud destination")
        identity["viper"] = {
            "bucket": source.bucket or bucket,
            "prefix": prefix,
            "destination": destination,
            "pins": pins,
        }
    cost = vp.get("cost", {})
    if "input_manifest" in cost:
        # The inventory fingerprints the declaration. VIPER still verifies artifact bytes.
        paths = cost.get("input_paths")
        _, digest = _inventory(source, cost["input_manifest"], paths, cost.get("bucket"))
        identity["inventory"] = {"sha256": digest, "paths": paths}
    return identity


def resolve(source, handoff):
    """A project may declare a literal size or select objects from a Git manifest."""
    project = tomllib.loads(source.manifests.get("pyproject.toml", b"").decode())
    options = project.get("tool", {}).get("vp", {}).get("cost")
    if options is None:
        return None
    if not isinstance(options, dict) or not options:
        raise ValueError("Expected a [tool.vp.cost] table")
    if "input_manifest" in options:
        if "input_bytes" in options:
            raise ValueError("Choose either input_manifest or input_bytes")
        options["input_bytes"], _ = _inventory(
            source,
            options.pop("input_manifest"),
            options.pop("input_paths", None),
            options.pop("bucket", None),
        )
    if (
        set(options)
        - {
            "location",
            "input_bytes",
            "output_bytes",
            "storage_hours",
            "publisher_seconds",
            "egress_destination",
            "egress_usd_per_gib",
        }
        or not options.get("location")
        or "input_bytes" not in options
    ):
        raise ValueError("Check [tool.vp.cost] keys, location and input size")
    if options.get("egress_destination") not in (None, "north-america") or (
        "egress_destination" in options and "egress_usd_per_gib" in options
    ):
        raise ValueError("Choose north-america or provide an effective egress rate")
    if not handoff:
        options.pop("publisher_seconds", None)
    return Workload(
        **options,
        handoff=bool(handoff),
        workspace_disk_gib=handoff["disk_gib"] if handoff else None,
    )
