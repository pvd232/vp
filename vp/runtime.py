"""Describe the immutable inputs of a project launch before admitting compute."""

import hashlib
import json
import re
import subprocess
import tomllib

from . import (
    costs,
    git_access,
    leases,
    ownership,
    project,
    restore,
    seed,
    worker,
    workload,
)
from .cloud import ApiError

PLATFORM = "linux-x86_64-ubuntu-24.04"


class InvalidRuntime(ValueError):
    """A diagnostic safe for the receipt, without private source content."""


def resolve(supported, complete, access, evidence):
    """Unknown access or a stale descriptor is never evidence of a cache miss."""
    if not supported:
        return "unsupported"
    if not complete:
        return "incomplete"
    if not access:
        return "unknown"
    return {
        "exact": "reuse",
        "remote": "copy",
        "missing": "build",
        "stale": "stale",
    }.get(evidence, "unknown")


def keys(*, scope, system, python, lean, sources, inputs):
    """A replica's location and the other layers never enter a layer's key."""
    layers = {
        "system": system,
        "python": python,
        "source": sources,
        "inputs": inputs,
        **{f"lean/{name}": value for name, value in lean.items()},
    }
    return {
        name: seed.fingerprint(
            {"schema": 1, "scope": scope, "layer": name, "inputs": payload}
        )
        for name, payload in layers.items()
    }


def _package_name(name):
    return re.sub("[-_.]+", "-", name).lower()


def _requirements(requirements, edges, variants):
    """Check explicit pins against the lock without choosing a platform variant."""
    direct = {edge["name"] for edge in edges}
    for requirement in requirements:
        match = re.match(r"\s*([\w.-]+)(?:\[[^]]+\])?\s*(.*)", requirement)
        if not match or _package_name(match[1]) not in direct:
            raise InvalidRuntime("Project dependency absent from uv.lock")
        candidates = variants.get(_package_name(match[1]), ())
        if match[2].startswith("@"):
            git = re.fullmatch(r"@\s*git\+(\S+)@([0-9a-f]{40})", match[2].strip())
            if not git or any(
                pkg["source"].get("git") != f"{git[1]}?rev={git[2]}#{git[2]}"
                for pkg in candidates
            ):
                raise InvalidRuntime("Git dependency differs from its committed pin")
        elif pin := re.fullmatch(r"==\s*([\w.+-]+)\s*", match[2]):
            if any(pkg.get("version") != pin[1] for pkg in candidates):
                raise InvalidRuntime("Locked version differs from project pin")


def _distribution(pkg):
    artifacts = list(pkg.get("wheels", []))
    if "sdist" in pkg:
        artifacts.append(pkg["sdist"])
    if not pkg.get("version") or not artifacts:
        raise InvalidRuntime("Missing locked distribution")
    for item in artifacts:
        if not item.get("url") or not re.fullmatch(
            r"sha256:[0-9a-f]{64}", item.get("hash", "")
        ):
            raise InvalidRuntime("Missing distribution URL or SHA-256")


def _edges(pkg, variants):
    """All fields of an edge must match the same locked package."""
    groups = [pkg.get("dependencies", [])]
    for section in ("optional-dependencies", "dev-dependencies"):
        groups.extend(pkg.get(section, {}).values())
    for group in groups:
        for edge in group:
            fields = [key for key in ("version", "source") if key in edge]
            if not any(
                all(edge[key] == candidate.get(key) for key in fields)
                for candidate in variants.get(edge["name"], ())
            ):
                raise InvalidRuntime("Dependency absent from uv.lock")


def _locked_sources(lock, sibling, metadata):
    """Check structural closure. The offline sync still verifies actual packages."""
    packages = lock.get("package", [])
    if lock.get("version") != 1 or not packages:
        raise InvalidRuntime("Missing versioned uv lock graph")
    roots = [
        p for p in packages if p["source"] in ({"editable": "."}, {"virtual": "."})
    ]
    project = metadata["project"]
    if len(roots) != 1 or roots[0]["name"] != _package_name(project["name"]):
        raise InvalidRuntime("Lock must identify exactly one committed project")
    root = roots[0]
    variants = {}
    for pkg in packages:
        variants.setdefault(pkg["name"], []).append(pkg)
    _requirements(
        project.get("dependencies", []), root.get("dependencies", []), variants
    )
    for extra, requirements in project.get("optional-dependencies", {}).items():
        edges = root.get("optional-dependencies", {}).get(_package_name(extra), [])
        # uv flattens self-referential extras into their component dependencies.
        _requirements(requirements, [*edges, root], variants)
    pins = []
    adjacent = False
    for pkg in packages:
        _edges(pkg, variants)
        name, source = pkg["name"], pkg["source"]
        if "git" in source:
            url, _, commit = source["git"].rpartition("#")
            origin = url.partition("?")[0]
            if not worker.credential_free_remote(origin) or not re.fullmatch(
                "[0-9a-f]{40}", commit
            ):
                raise InvalidRuntime("Unpinned or unsafe Git dependency")
            pins.append((name, restore.repository_id(origin, name, ""), commit))
        elif source in ({"editable": "../viper"}, {"directory": "../viper"}):
            if not sibling or name != "viper-provenance":
                raise InvalidRuntime("Unpinned adjacent dependency")
            adjacent = True
            pins.append((name, restore.repository_id(sibling[0], name, ""), sibling[1]))
        elif source.get("registry"):
            _distribution(pkg)
        elif pkg is not root:
            raise InvalidRuntime("Unsupported locked source")
    if sibling and not adjacent:
        raise InvalidRuntime("Missing pinned sibling in uv.lock")
    return sorted(pins)


def _adjacent(sibling, targets):
    """Read pinned metadata only. The launcher's sibling checkout may be unrelated."""
    origin, revision = sibling
    slug = git_access._github_slug(origin)

    def read(path, field):
        result, _ = git_access._probe(
            None,
            "gh",
            "api",
            "--hostname",
            "github.com",
            f"repos/{slug}/contents/{path}?ref={revision}",
            "--jq",
            field,
        )
        if not result:
            raise OSError("Cannot verify the pinned VIPER build inputs")
        return result

    metadata = tomllib.loads(read("pyproject.toml", ".content | @base64d"))
    lean = None
    if targets:
        tree = read("", '.[] | select(.name == "lean" and .type == "dir") | .sha')
        toolchain = read("lean/lean-toolchain", ".content | @base64d")
        lean = _lean(tree, toolchain, targets)
    return metadata.get("build-system", {}), lean


def _lean(tree, toolchain, targets):
    # The Git tree covers lake-manifest.json and the remaining Lean sources.
    if not re.fullmatch("[0-9a-f]{40}", tree) or not re.fullmatch(
        r"leanprover/lean4:v\d+\.\d+\.\d+", toolchain
    ):
        raise InvalidRuntime("Expected a pinned Lean tree and toolchain")
    script = project.SCRIPTS / "install_lean.sh"
    return {
        "tree": tree,
        "toolchain": toolchain,
        "targets": targets,
        "platform": PLATFORM,
        "recipe": hashlib.sha256(script.read_bytes()).hexdigest(),
    }


def _components(source, kind):
    """Use the same frozen Git manifests and target names as the image seed."""
    files = source.manifests
    if missing := [key for key in seed.INPUTS if not files.get(key)]:
        raise InvalidRuntime("Missing committed " + ", ".join(missing))
    if not re.fullmatch("[0-9a-f]{40}", source.revision):
        raise InvalidRuntime("Expected an immutable source revision")
    version = files[".python-version"].decode().strip()
    if not re.fullmatch(r"3\.1[1-4](?:\.\d+)?", version):
        raise InvalidRuntime("Expected one CPython version")
    root = source.bundle.parent / "source"
    if seed.MARKER in files:
        expected = seed.identity(root, source.revision, source.name, files)
        if not expected or json.loads(files[seed.MARKER]) != expected:
            raise InvalidRuntime("Project seed does not match the committed manifests")
    metadata = tomllib.loads(files["pyproject.toml"].decode())
    tool = metadata.get("tool", {})
    vp = tool.get("vp", {})
    sibling = worker.adjacent_viper(source)
    pins = _locked_sources(tomllib.loads(files["uv.lock"].decode()), sibling, metadata)
    sources = {"revision": source.revision, "dependencies": pins}
    builds = [metadata.get("build-system", {})]
    lean = {}
    if sibling:
        backend, build = _adjacent(sibling, vp.get("viper-lean-targets"))
        builds.append(backend)
        if build:
            lean["viper-lake"] = build
    if targets := vp.get("lean-targets"):
        tree = json.loads(files[seed.MARKER])["lean_tree"]
        pin = (
            seed.git(
                source.bundle.parent / "source",
                "show",
                f"{source.revision}:lean/lean-toolchain",
            )
            .decode()
            .strip()
        )
        lean["project-lake"] = _lean(tree, pin, targets)
    if len({build["toolchain"] for build in lean.values()}) > 1:
        raise InvalidRuntime("Lean toolchains disagree")
    recipe, tools = project.recipe_inputs()
    scripts = project.project_recipe()
    python = {
        "bootstrap": {
            name: hashlib.sha256(scripts[name]).hexdigest()
            for name in ("seed.py", "project_seed.sh")
        },
        "lock": hashlib.sha256(files["uv.lock"]).hexdigest(),
        "runtime": version,
        "abi": "cp" + "".join(version.split(".")[:2]),
        "platform": PLATFORM,
        "target": "cuda" if kind == "gpu" else "cpu",
        "build": builds,
        "recipe": recipe,
        "uv": hashlib.sha256(tools["install_uv.sh"]).hexdigest(),
        "selection": {
            "uv": tool.get("uv", {}),
            "groups": metadata.get("dependency-groups", {}),
            "extras": metadata["project"].get("optional-dependencies", {}),
            "dependencies": metadata["project"].get("dependencies", []),
            "requires-python": metadata["project"].get("requires-python"),
        },
    }
    inputs = workload.input_identity(source)
    return {"python": python, "lean": lean, "sources": sources, "inputs": inputs}


def _boot(cloud, req, selection):
    """Pin a concrete image even when the request names a moving family."""
    path = leases._image_path(req.image or leases.IMAGES[req.kind])
    if not re.fullmatch(
        r"projects/[a-z0-9-]+/global/images/(?:family/)?[a-z0-9-]+", path
    ):
        raise InvalidRuntime("Expected a Compute Engine image")
    image = cloud.call(
        "https://compute.googleapis.com/compute/v1/" + path, missing=True
    )
    if (
        not image
        or image.get("status") != "READY"
        or not re.fullmatch("[0-9]+", image.get("id", ""))
    ):
        raise InvalidRuntime("Boot image is missing or not ready")
    if req.kind == "cpu" and selection.get("image_id", image["id"]) != image["id"]:
        raise InvalidRuntime("Selected boot image changed")
    if "/family/" in path:
        name = image.get("name", "")
        if not re.fullmatch(r"[a-z][a-z0-9-]{0,62}", name):
            raise InvalidRuntime("Cannot resolve the boot image family")
        path = path.split("/family/")[0] + "/" + name
    return {
        "id": image["id"],
        "path": path,
        "architecture": image.get("architecture", "X86_64"),
    }


def audience(cloud, source):
    owner = ownership.owner_id(cloud)
    repo = restore.repository_id(source.origin, source.name, "")
    return seed.fingerprint([cloud.project, owner, repo])


def plan(cloud, req, source, selection):
    """Describe image evidence before resolving the actual placement."""
    scope = audience(cloud, source)
    result = {"schema": 1, "scope": scope, "layers": {}}
    building = selection["match"] == "build"
    exact = selection["match"] == "exact" and seed.MARKER in source.manifests
    private = req.nat == "private" or (req.nat == "auto" and (exact or building))
    supported = not req.machine.startswith(("t2a-", "c4a-", "n4a-", "a4x-", "a4xmax-"))
    try:
        components = _components(source, req.kind)
        boot = None if building and req.kind == "cpu" else _boot(cloud, req, selection)
    except (
        ValueError,
        ApiError,
        OSError,
        subprocess.SubprocessError,
        AttributeError,
        KeyError,
        TypeError,
    ) as exc:
        inaccessible = isinstance(exc, (ApiError, OSError, subprocess.SubprocessError))
        reason = (
            "Cannot read launch metadata"
            if inaccessible
            else "Cannot verify boot image or committed runtime inputs"
        )
        if isinstance(exc, InvalidRuntime):
            reason = str(exc)
        if private:
            raise InvalidRuntime(reason) from exc
        action = "unknown" if inaccessible else "incomplete"
        result.update(action=action if supported else "unsupported", reason=reason)
        return result
    system = None
    if boot:
        supported = supported and boot["architecture"] == "X86_64"
        if req.kind == "gpu":
            cuda = re.search(r"/common-(cu[0-9]+)-", boot["path"])
            supported = supported and cuda is not None
            if cuda:
                components["python"]["target"] = cuda[1]
        system = dict(boot, platform=PLATFORM, recipe=components["python"]["recipe"])
        result.update(image_id=boot["id"], image=boot["path"])
    if private and not supported:
        raise InvalidRuntime(
            "Private runtime requires Linux x86-64 and a supported image"
        )
    fingerprints = keys(scope=scope, system=system, **components)
    result["lean"] = "required" if components["lean"] else "not applicable"
    for name, key in fingerprints.items():
        evidence = "unknown"
        reason = "Regional manifest not inspected"
        if name == "system":
            if boot:
                evidence, reason = "exact", "Selected boot image"
            else:
                key = None
                evidence, reason = (
                    "missing",
                    "Boot image ID pending project image build",
                )
        elif name == "source":
            reason = "Frozen Git commit, cloud reader unverified"
        elif name == "inputs":
            reason = (
                "Committed input declarations"
                if components["inputs"]
                else "No pinned inputs"
            )
        elif exact:
            evidence, reason = "exact", "Exact image seed, verify offline on worker"
        elif building:
            evidence, reason = "missing", "Project image build required"
        elif selection["match"] == "compatible":
            evidence, reason = "stale", "Compatible image requires revalidation"
        if not supported:
            reason = "Unsupported architecture or CUDA target"
        action = resolve(supported, True, evidence != "unknown", evidence)
        included = action == "reuse"
        result["layers"][name] = {
            "key": key,
            "action": action,
            "reason": reason,
            "expected_bytes": 0 if included else None,
            "cost_usd": 0 if included else None,
            "quote_reason": None
            if included
            else "No verified archive size or transfer quote",
        }
    return result


def for_region(identity, region, source, work):
    """Quote incremental transfers again if admission moved to another region."""
    layers = {key: dict(value) for key, value in identity["layers"].items()}
    if "inputs" in layers and work:
        quote = (
            costs.input_transfer(work.location, region, work.input_bytes)
            if region
            else None
        )
        layers["inputs"].update(
            expected_bytes=work.input_bytes,
            cost_usd=quote,
            quote_reason=None if quote is not None else "Unknown input transfer rate",
        )
    if "source" in layers and source.cached_source and "size" in source.cached_source:
        layers["source"].update(
            expected_bytes=source.cached_source["size"],
            quote_reason="Unknown source transfer rate",
        )
    return dict(identity, region=region, layers=layers)
