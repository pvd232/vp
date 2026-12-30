"""Prepare and verify a source-bound project seed without retaining a checkout in the image."""

import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import tomllib
from pathlib import Path

MARKER = "project-seed.json"
LAYERS = "cache-layers.json"
INPUTS = ("pyproject.toml", "uv.lock", ".python-version")
SEED = Path("/opt/vp-seed")


def git(repo, *args):
    return subprocess.check_output(["git", "-C", repo, *args])


def pinned_git_viper(project, source, manifests):
    """Recognize a full Git pin resolved by uv without a sibling checkout."""
    if not all(k in manifests for k in INPUTS):
        return False
    if isinstance(source, dict) and source.get("git"):
        url, rev = source["git"], source.get("rev")
        if not isinstance(rev, str) or not re.fullmatch(r"[0-9a-f]{40}", rev):
            return False
    else:
        for dependency in project.get("dependencies", []):
            match = re.fullmatch(
                r"viper-provenance(?:\[[^\]]+\])?\s*@\s*git\+(\S+)@([0-9a-f]{40})",
                dependency.strip(),
            )
            if match:
                url, rev = match.groups()
                break
        else:
            return False
    locked = tomllib.loads(manifests["uv.lock"].decode())
    return any(
        package.get("name") == "viper-provenance"
        and package.get("source", {}).get("git") == f"{url}?rev={rev}#{rev}"
        for package in locked.get("package", [])
    )


def identity(repo, revision, name, manifests):
    """Key the environment by exact build inputs, not unrelated experiment commits."""
    manifest = manifests.get("pyproject.toml")
    if not manifest:
        return None
    metadata = tomllib.loads(manifest.decode())
    tool = metadata.get("tool", {})
    config = tool.get("vp", {})
    dep = tool.get("uv", {}).get("sources", {}).get("viper-provenance", {})
    adjacent = isinstance(dep, dict) and dep.get("path") == "../viper"
    targets = {k: config.get(k, []) for k in ("lean-targets", "viper-lean-targets")}
    if (
        not adjacent
        and not any(targets.values())
        and not pinned_git_viper(metadata.get("project", {}), dep, manifests)
    ):
        return None
    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,62}", name):
        raise ValueError("Invalid image project directory name")
    if not all(k in manifests for k in INPUTS):
        raise ValueError("Project images require committed Python manifests")
    for k, items in targets.items():
        if not isinstance(items, list) or any(
            not isinstance(t, str) or not re.fullmatch(r"[A-Za-z][A-Za-z0-9_.]*", t)
            for t in items
        ):
            raise ValueError(f"Invalid Lake targets in {k}")
    pin = config.get("viper-revision") if adjacent else None
    if adjacent and (
        not isinstance(pin, str) or not re.fullmatch(r"[0-9a-f]{40}", pin)
    ):
        raise ValueError("Project image requires a pinned VIPER revision")
    if targets["viper-lean-targets"] and not adjacent:
        raise ValueError("VIPER Lean targets require the pinned adjacent checkout")
    tree = (
        git(repo, "rev-parse", f"{revision}:lean").decode().strip()
        if targets["lean-targets"]
        else None
    )
    return {
        "schema": 1,
        "project": name,
        "manifests": {k: hashlib.sha256(manifests[k]).hexdigest() for k in INPUTS},
        "lean_tree": tree,
        "viper_revision": pin,
        **targets,
    }


def current_identity(root):
    """Bind the actual source checkout to its own committed inputs and VIPER pin."""
    revision = git(root, "rev-parse", "HEAD").decode().strip()
    manifests = {k: git(root, "show", f"{revision}:{k}") for k in INPUTS}
    actual = identity(root, revision, root.name, manifests)
    if actual and (
        actual["viper_revision"]
        and git(root.parent / "viper", "rev-parse", "HEAD").decode().strip()
        != actual["viper_revision"]
    ):
        raise ValueError("Project seed VIPER checkout differs from its pin")
    return actual


def checked_identity(root, expected):
    """Reconstruct the exact launch identity from the fresh pinned checkout."""
    if current_identity(root) != expected:
        raise ValueError("Project seed differs from checked-out build inputs")


def fingerprint(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True).encode()).hexdigest()


def layers(root, actual):
    """Fingerprint independently replaceable wheel/runtime and Lean build inputs.

    An editable package's source revision is never the Python cache key: uv
    synchronizes the actual checkout and verifies its committed lock separately.
    Lean caches are tied to each repository's Lean tree, toolchain and targets.
    """
    python = {
        "runtime": actual["manifests"][".python-version"],
        "lock": actual["manifests"]["uv.lock"],
    }
    repos = [root]
    if actual["viper_revision"]:
        repos.append(root.parent / "viper")
    python["build"] = fingerprint(
        [
            tomllib.loads(git(repo, "show", "HEAD:pyproject.toml").decode()).get(
                "build-system", {}
            )
            for repo in repos
        ]
    )
    lean = {}
    for directory, targets, name in builds(root, actual):
        repo = directory.parent
        toolchain = git(repo, "show", "HEAD:lean/lean-toolchain").decode().strip()
        if not re.fullmatch(r"leanprover/lean4:v\d+\.\d+\.\d+", toolchain):
            raise ValueError("Expected a pinned Lean release")
        lean[name] = {
            "tree": git(repo, "rev-parse", "HEAD:lean").decode().strip(),
            "toolchain": toolchain,
            "targets": targets,
        }
    return {"schema": 1, "project": actual["project"], "python": python, "lean": lean}


def builds(root, expected):
    """Resolve the two sets of explicitly selected Lean targets."""
    return [
        (repo / "lean", expected[key], name)
        for repo, key, name in (
            (root.parent / "viper", "viper-lean-targets", "viper-lake"),
            (root, "lean-targets", "project-lake"),
        )
        if expected[key]
    ]


def run(args, *, cwd=None, env=None):
    subprocess.run(args, cwd=cwd, env=env, check=True)


def lake_build(directory, targets, *, verify=False):
    print(
        f"VP_STAGE {'Checking cached' if verify else 'Building'} Lean targets · {directory.parent.name}",
        flush=True,
    )
    run(
        [
            Path.home() / ".elan/bin/lake",
            *(["--no-build"] if verify else []),
            "build",
            *targets,
        ],
        cwd=directory,
    )


def lake(root, expected, *, verify=False):
    for directory, targets, _ in builds(root, expected):
        lake_build(directory, targets, verify=verify)


def move_seed(source, destination, *, privileged=False, bind=False):
    if destination.exists() or destination.is_symlink():
        raise ValueError(f"Seed destination already exists: {destination}")
    destination.parent.mkdir(parents=True, exist_ok=True)
    prefix = ["sudo", "-n"] if privileged else []
    if bind:
        # A writable image clone is already the backing store; copying it to the
        # GPU boot disk needlessly transfers gigabytes and uses extra capacity.
        destination.mkdir()
        run([*prefix, "mount", "--bind", source, destination])
        # The private backing disk is mounted by worker setup and survives a reboot.
        # Record each bind only for that managed cache disk.
        if source.is_relative_to(Path("/mnt/vp-cache")):
            if any(ch.isspace() for ch in str(source) + str(destination)):
                raise ValueError("Unexpected whitespace in managed cache mount")
            subprocess.run(
                [*prefix, "tee", "-a", "/etc/fstab"],
                input=(
                    f"{source} {destination} none bind,nofail,"
                    "x-systemd.requires-mounts-for=/mnt/vp-cache 0 0\n"
                ),
                text=True,
                stdout=subprocess.DEVNULL,
                check=True,
            )
    else:
        run([*prefix, "mv", "-T", source, destination])
    if privileged:
        run([*prefix, "chown", "-R", f"{os.getuid()}:{os.getgid()}", destination])


def seed_exists(path, kind="-d"):
    return (
        subprocess.run(["sudo", "-n", "test", kind, path], check=False).returncode == 0
    )


def seed_json(path):
    return json.loads(subprocess.check_output(["sudo", "-n", "cat", path]))


def claim(root, *, strict=False, seed=None):
    """Claim validated donor layers and rebuild only changed Lean inputs.

    A cache image can be a donor for a newer source revision. It never authenticates
    the selected source; the current checkout and its own VIPER pin are checked
    first. Exact image verification remains offline and never silently rebuilds.
    """
    seed = Path(seed if seed is not None else os.environ.get("VP_SEED_DIR", SEED))
    marker = seed / MARKER
    if not seed.is_dir() or not seed_exists(marker, "-f"):
        if strict:
            raise ValueError("Missing exact project image seed")
        return False
    donor = seed_json(marker)
    actual = current_identity(root)
    if (
        not actual
        or donor.get("schema") != 1
        or donor.get("project") != actual["project"]
    ):
        if strict:
            raise ValueError("Project seed differs from checked-out build inputs")
        return False
    exact = donor == actual
    if strict and not exact:
        raise ValueError("Project seed differs from checked-out build inputs")
    current = layers(root, actual)
    donor_layers = (
        seed_json(seed / LAYERS) if seed_exists(seed / LAYERS, "-f") else None
    )
    if strict and donor_layers is None:
        raise ValueError("Missing exact image cache layer identity")
    if donor_layers is not None:
        if (
            donor_layers.get("schema") != 1
            or donor_layers.get("project") != actual["project"]
        ):
            raise ValueError("Invalid image cache layer identity")
        if strict and donor_layers != current:
            raise ValueError(
                "Image cache layer identity differs from checked-out build inputs"
            )
    targets = builds(root, actual)
    if not targets:
        return True
    if not seed_exists(seed / "elan"):
        if strict:
            raise ValueError("Missing Lean toolchain in exact image")
        return False
    pins = {component["toolchain"] for component in current["lean"].values()}
    if len(pins) != 1:
        raise ValueError("Expected matching pinned Lean toolchains")
    pin = next(iter(pins))
    # Elan's on-disk directory spelling encodes its release pin. Keep the
    # cached toolchain when the code changed, but do not try old binaries for
    # an absent toolchain. Existing provisioning will install that new pin.
    cached_toolchain = (
        seed / "elan/toolchains" / pin.replace("/", "--").replace(":", "---")
    )
    toolchain_present = seed_exists(cached_toolchain / "bin/lean", "-x")
    external = seed != SEED
    if strict and not toolchain_present:
        raise ValueError("Exact image lacks its committed Lean toolchain")
    move_seed(seed / "elan", Path.home() / ".elan", privileged=True, bind=external)
    if not toolchain_present:
        return False
    for directory, selected, name in targets:
        exists = seed_exists(seed / name)
        if strict and not exists:
            raise ValueError(f"Missing exact Lean build cache: {name}")
        component = current["lean"][name]
        if exists:
            # Always let Lake check the actual current source and dependency
            # traces. This is crucial for old seed markers lacking layer keys.
            move_seed(seed / name, directory / ".lake", privileged=True, bind=external)
        same_component = (
            donor_layers is None or donor_layers.get("lean", {}).get(name) == component
        )
        if exists and (strict or same_component):
            try:
                lake_build(directory, selected, verify=True)
                continue
            except subprocess.CalledProcessError:
                if strict:
                    raise
        lake_build(directory, selected)
    return True


def clone_inputs(work, expected):
    """Materialize pinned sources only on the temporary builder/verifier disk."""
    launch = json.loads((work / "build-source.json").read_bytes())
    root = Path.home() / "projects" / expected["project"]
    root.parent.mkdir(exist_ok=True)
    if url := launch.get("url"):
        if not re.fullmatch(
            r"https://github[.]com/[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+[.]git", url
        ):
            raise ValueError("Invalid public image source")
        run(["git", "init", "--quiet", root])
        run(
            [
                "git",
                "-C",
                root,
                "-c",
                "fetch.fsckObjects=true",
                "fetch",
                "--quiet",
                "--no-tags",
                "--depth=1",
                "--",
                url,
                launch["revision"],
            ]
        )
        run(["git", "-C", root, "checkout", "--quiet", "--detach", "FETCH_HEAD"])
    else:
        run(
            [
                "git",
                "clone",
                "--quiet",
                "--single-branch",
                "--branch",
                launch["branch"],
                "--",
                work / "source.bundle",
                root,
            ]
        )
    if git(root, "rev-parse", "HEAD").decode().strip() != launch["revision"]:
        raise ValueError(
            "Image builder project checkout differs from its selected commit"
        )
    if expected["viper_revision"]:
        run(
            [
                "git",
                "clone",
                "--quiet",
                "--single-branch",
                "--branch",
                "vp-viper",
                "--",
                work / "viper.bundle",
                root.parent / "viper",
            ]
        )
    checked_identity(root, expected)
    return root


def python_check(work, root, mode, target):
    """Use the existing public recipe with the actual adjacent source checkout present."""
    links = []
    for name in (
        "claim_image.sh",
        "build_tools.sh",
        "check_python.sh",
        "tunnel_tools.py",
        "desktop-commander.package-lock.json",
    ):
        source = work / name
        if source.is_file():
            dest = root / name
            dest.symlink_to(source)
            links.append(dest)
    env = {**os.environ, "PATH": f"{work}:{os.environ['PATH']}"}
    if mode == "verify":
        # The public check explicitly runs uv python install --no-bin. It
        # needs manual installs enabled even to discover a cached runtime.
        env.update(UV_OFFLINE="1", UV_PYTHON_DOWNLOADS="manual")
    try:
        run(
            [
                "bash",
                work / "base_check_image.sh",
                mode,
                *([target] if mode == "seed" else []),
            ],
            cwd=root,
            env=env,
        )
    finally:
        for dest in links:
            dest.unlink()

    # Build the actual checkout without temporary recipe files. On the
    # verifier discard the partial install to exercise a cold worker sync.
    if mode == "seed":
        env.update(
            UV_PYTHON_INSTALL_DIR=str(target / "python"),
            UV_CACHE_DIR=str(target / "cache"),
            UV_PROJECT_ENVIRONMENT=str(target / "check"),
        )
    else:
        shutil.rmtree(root / ".venv")
        env.update(
            UV_PYTHON_DOWNLOADS="never", UV_PROJECT_ENVIRONMENT=str(root / ".venv")
        )
    run(
        ["uv", "sync", "--locked", *(["--offline"] if mode == "verify" else [])],
        cwd=root,
        env=env,
    )
    if mode == "verify":
        run(
            ["uv", "pip", "check", "--python", root / ".venv/bin/python"],
            cwd=root,
            env=env,
        )


def image_check(mode, target=SEED):
    work = Path(__file__).resolve().parent
    expected = json.loads((work / MARKER).read_bytes())
    if mode == "seed":
        packages = [p for p in ("git", "zstd") if not shutil.which(p)]
        if not shutil.which("cc") or not shutil.which("make"):
            packages.append("build-essential")
        if packages:
            run(
                [
                    "sudo",
                    "-n",
                    "apt-get",
                    "-qq",
                    "install",
                    "-y",
                    "--no-install-recommends",
                    *packages,
                ]
            )
    root = clone_inputs(work, expected)
    python_check(work, root, mode, target)
    if mode == "seed":
        targets = builds(root, expected)
        if targets:
            pins = {
                (directory / "lean-toolchain").read_text().strip()
                for directory, _, _ in targets
            }
            if len(pins) != 1 or not re.fullmatch(
                r"leanprover/lean4:v\d+\.\d+\.\d+", next(iter(pins))
            ):
                raise ValueError("Expected matching pinned Lean toolchains")
            run(["bash", work / "install_lean.sh", next(iter(pins))])
            lake(root, expected)
            move_seed(Path.home() / ".elan", target / "elan")
            for directory, _, name in targets:
                move_seed(directory / ".lake", target / name)
        (target / MARKER).write_bytes((work / MARKER).read_bytes())
        (target / LAYERS).write_text(json.dumps(layers(root, expected), sort_keys=True))
    elif not claim(root, strict=True, seed=target):
        raise ValueError("Missing project seed on the verifier")
    print(
        "Verified project seed" if mode == "verify" else "Project build seed ready",
        flush=True,
    )


if __name__ == "__main__":
    if sys.argv[1:2] == ["seed"]:
        image_check("seed", Path(sys.argv[2]))
    elif sys.argv[1:] in ([], ["verify"]):
        image_check("verify")
    else:
        raise SystemExit("Expected seed PATH or verify")
