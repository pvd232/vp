"""Pin Git inputs locally, choose an image and reconstruct the checkout over IAP."""

import hashlib
import json
import os
import re
import shlex
import shutil
import subprocess
import tarfile
import tempfile
import tomllib
from dataclasses import dataclass, replace
from pathlib import Path
from urllib.parse import quote

from . import config, progress, project, seed
from .cloud import instances
from .environment import viper_bucket, viper_settings, workspace_disk_gib
from .leases import IMAGES, matches_resource
from .seed import MARKER as PROJECT_SEED_MARKER

ROOT = Path(__file__).resolve().parents[1]
DEFAULT = {"cpu": "ubuntu", "gpu": "cuda"}
PROJECT_NAME = r"[A-Za-z0-9][A-Za-z0-9_.-]{0,62}"
# Only credential-free transports and repository paths can appear on a worker.
_HOST = r"[A-Za-z0-9][A-Za-z0-9.-]*"
_REMOTE = re.compile(
    rf"(?:git@{_HOST}:|(?:https://|ssh://(?:git@)?){_HOST}(?::[0-9]+)?/)"
    r"(?P<path>(?:[A-Za-z0-9_.-]+/)*[A-Za-z0-9_.-]+)"
)


@dataclass(frozen=True)
class Source:
    """A committed branch and the minimum checkout metadata needed by the VM."""

    name: str
    branch: str
    revision: str
    origin: str
    bundle: Path
    manifests: dict[str, bytes]
    bucket: str | None = None
    dirty: bool = False
    user_name: str = ""
    user_email: str = ""
    recovery: Path | None = None
    viper_manifest: bytes | None = None
    fetch_url: str | None = None
    cached_source: dict | None = None
    runtime: dict | None = None


def credential_free_remote(value):
    """Return a portable SSH or HTTPS repository URL, or an empty string."""
    match = _REMOTE.fullmatch(value)
    if match and not {".", ".."}.intersection(match["path"].split("/")):
        return value
    return ""


def checkout(value):
    """Resolve a path, an unambiguous project name or a credential-free Git URL."""
    value = str(value)
    if credential_free_remote(value):
        return value
    path = Path(value).expanduser()
    if not path.exists() and re.fullmatch(PROJECT_NAME, value):
        roots = (Path.home() / "projects", Path.home() / "Developer")
        found = {root / value for root in roots if (root / value / ".git").exists()}
        if not found:
            found = {
                (parent / value).resolve()
                for root in roots
                for parent in root.glob("*")
                if not parent.name.startswith(".")
                and not parent.is_symlink()
                and (parent / value / ".git").exists()
            }
        if len(found) > 1:
            raise ValueError(
                "Several checkouts match. Supply the full repository path."
            )
        if found:
            path = found.pop()
    if path.is_dir():
        result = subprocess.run(
            ["git", "-C", path, "rev-parse", "--show-toplevel"],
            text=True,
            capture_output=True,
            check=False,
        )
        if result.returncode == 0:
            return Path(result.stdout.strip()).resolve()
    if re.fullmatch(PROJECT_NAME, value):
        raise ValueError(
            f"No accessible GitHub repository or local checkout named {value}. "
            "Check gh auth status, or supply a checkout path or repository URL."
        )
    raise ValueError(
        "Choose a Git checkout or an SSH or HTTPS repository URL without credentials"
    )


def _config(repo, key):
    result = subprocess.run(
        ["git", "-C", repo, "config", "--get", key],
        text=True,
        capture_output=True,
        check=False,
    )
    value = result.stdout.strip()
    return value if not result.returncode and value.isprintable() else ""


def _reference(name, remote):
    """Borrow objects only from an unambiguous checkout of the same GitHub repo."""
    from .git_access import _github_slug

    slug = _github_slug(remote)
    if not slug:
        return None
    try:
        path = checkout(name)
    except (ValueError, OSError):
        return None
    origin = _github_slug(_config(path, "remote.origin.url"))
    if not origin or origin.casefold() != slug.casefold():
        return None
    # Git skips shallow references itself. A partial clone may lack older blobs.
    partial = subprocess.run(
        [
            "git",
            "-C",
            path,
            "config",
            "--local",
            "--get-regexp",
            r"^remote\..*\.promisor$",
        ],
        check=False,
        capture_output=True,
    )
    return path if partial.returncode == 1 else None


def prepare(value, branch, directory):
    """Freeze one branch without copying local edits, credentials or Git config.

    Previews and image inspection read pinned manifests without a transfer bundle.
    """
    path = checkout(value)
    local = isinstance(path, Path)
    name = (
        path.name
        if local
        else _REMOTE.fullmatch(path)["path"].split("/")[-1].removesuffix(".git")
    )
    if not re.fullmatch(PROJECT_NAME, name):
        raise ValueError("Unsupported project directory name")
    if branch and (
        branch.startswith("-")
        or subprocess.run(
            ["git", "check-ref-format", "refs/heads/" + branch], check=False
        ).returncode
    ):
        raise ValueError("Invalid project branch")
    repo = directory / "source"
    archive = directory / "source.bundle"
    clone = ["git"]
    if not local and path.startswith("https://github.com/") and shutil.which("gh"):
        # Use the active gh login for private clones without persisting credentials.
        clone.extend(
            ["-c", "credential.https://github.com.helper=!gh auth git-credential"]
        )
    clone.extend(["clone", "--progress", "--bare", "--single-branch", "--no-tags"])
    if not local and (reference := _reference(name, path)):
        # Git selects the live remote ref, downloads only missing objects and
        # detaches the frozen checkout from the local object store.
        clone += ["--reference-if-able", reference, "--dissociate"]
    if branch:
        clone += ["--branch", branch]
    progress.stage("Cloning project", name)
    progress.run_git([*clone, "--", path, repo], repo)
    progress.stage("Checking project and image")

    def git(*args, **kwargs):
        return subprocess.check_output(["git", "-C", repo, *args], **kwargs)

    ref = subprocess.run(
        ["git", "-C", repo, "symbolic-ref", "-q", "HEAD"],
        text=True,
        capture_output=True,
        check=False,
    ).stdout.strip()
    if not ref.startswith("refs/heads/") or branch and ref != "refs/heads/" + branch:
        raise ValueError("Select a branch instead of a tag or detached commit")
    branch = ref.removeprefix("refs/heads/")
    revision = git("rev-parse", ref, text=True).strip()
    if git("rev-parse", "--is-shallow-repository").strip() != b"false":
        raise ValueError("Use a full checkout to preserve project history")
    origin = (
        credential_free_remote(_config(path, "remote.origin.url")) if local else path
    )
    dirty = local and bool(
        subprocess.check_output(
            [
                "git",
                "--no-optional-locks",
                "-C",
                path,
                "status",
                "--porcelain",
                "--untracked-files=normal",
                "--ignore-submodules=none",
            ]
        )
    )
    paths = git("ls-tree", "--name-only", ref).decode().splitlines()
    manifests = {
        key: git("show", f"{ref}:{key}") for key in project.MANIFESTS if key in paths
    }
    if build_identity := seed.identity(repo, revision, name, manifests):
        manifests[seed.MARKER] = json.dumps(build_identity, sort_keys=True).encode()
    identity = path if local else repo
    return Source(
        name,
        branch,
        revision,
        origin,
        archive,
        manifests,
        bucket=viper_bucket(repo, revision),
        viper_manifest=git("show", f"{ref}:viper.toml")
        if "viper.toml" in paths
        else None,
        dirty=dirty,
        user_name=_config(identity, "user.name"),
        user_email=_config(identity, "user.email"),
    )


def ensure_source_bundle(source):
    """Materialize a bundle only for an offline transfer or a separate image builder."""
    if not source.bundle.is_file():
        repo = source.bundle.parent / "source"
        ref = "refs/heads/" + source.branch
        if (
            subprocess.check_output(
                ["git", "-C", repo, "rev-parse", ref], text=True
            ).strip()
            != source.revision
        ):
            raise ValueError("Frozen source revision changed")
        progress.stage("Bundling project", source.name)
        subprocess.run(
            [
                "git",
                "-C",
                repo,
                "-c", "pack.threads=1",
                "-c", "pack.window=0",
                "-c", "pack.compression=1",
                "bundle",
                "create",
                "--quiet",
                source.bundle.resolve(),
                ref,
            ],
            check=True,
        )
    return source.bundle


def size_workspace_disk(cloud, req, source, *, minimal=False):
    """Budget a worker before checking quotas or allocating its boot disk."""
    if minimal or not source:
        return req
    manifest = source.manifests.get("pyproject.toml")
    config = (
        tomllib.loads(manifest.decode()).get("tool", {}).get("vp", {})
        if manifest
        else {}
    )
    hydrate = config.get("hydrate") is True and req.kind == "cpu"
    inputs = config.get("inputs", {})
    if not hydrate and not inputs:
        return req
    if source.viper_manifest is None:
        if hydrate or inputs:
            raise ValueError("Provisioning requires a VIPER cloud workspace")
        return req
    _, prefix, destination = viper_settings(
        tomllib.loads(source.viper_manifest.decode())
    )
    if destination == "local":
        if hydrate or inputs:
            raise ValueError("Provisioning requires a VIPER cloud workspace")
        return req
    progress.stage("Sizing boot disk from VIPER metadata")
    return replace(
        req,
        disk_gib=workspace_disk_gib(
            cloud,
            source.bucket,
            prefix,
            destination,
            req.disk,
            hydrate=hydrate,
            inputs=inputs,
        ),
    )


def tunnel_label(resource):
    """Keep rotations of one secret on the same worker."""
    return hashlib.sha256(resource.split("/versions/")[0].encode()).hexdigest()[:32]


def prepare_tunnel(cloud, resource, *, vm=None, plan=False):
    """Check availability and confirm access before either installation path."""
    from . import gcp_setup

    label = tunnel_label(resource)
    existing = vm["labels"].get("vp-tunnel") if vm else None
    if existing and existing != label:
        raise ValueError("This VM already has a different tunnel.")
    check_tunnel(cloud, label, lease=vm if existing else None)
    if not plan:
        progress.stage("Checking worker access to the tunnel secret")
        gcp_setup.ensure_tunnel_access(cloud, resource)
    return label


def tunnel_argv(resource, instance_id, *, stream=False):
    """Run one installer under a VM-local lock, including on older workers."""
    script = "-" if stream else "vp/tunnel.py"
    return [
        "flock",
        "-w",
        "120",
        "." if stream else "vp",
        "/usr/bin/python3",
        "-IB",
        script,
        "setup",
        resource,
        instance_id,
    ]


def install_tunnel(instance_id, resource, *, host=None, verbose=False):
    """Use the current installer in the worker bundle, locally or over IAP."""
    argv = tunnel_argv(resource, instance_id, stream=True)
    # Python resolves <stdin> beside the worker's installed tunnel.py.
    directory = Path.home() / "tools/vp/vp"
    if host is not None:
        _, ssh, flags = host
        command = 'cd "$HOME/tools/vp/vp" && ' + shlex.join(argv)
        argv = [*ssh, "--command=" + command, *flags]
    with (ROOT / "vp/tunnel.py").open("rb") as script:
        progress.run_setup(
            argv, stdin=script, verbose=verbose, cwd=directory if host is None else None
        )


class TunnelReservedError(ValueError):
    """An otherwise valid tunnel belongs to another worker."""


def available_tunnel(cloud, candidates):
    """Choose the first unreserved slot; propagate inventory failures immediately."""
    reserved = []
    for resource in candidates:
        try:
            check_tunnel(cloud, tunnel_label(resource))
        except TunnelReservedError as error:
            reserved.append(str(error))
        else:
            return resource
    raise ValueError("All configured tunnels are reserved. " + " ".join(reserved))


def check_tunnel(cloud, label, *, lease=None):
    """Require a free secret before admission and the leased instance alone at setup."""
    found = False
    for vm in instances(cloud, "vp-tunnel", label, "name,id,labels"):
        if vm.get("labels", {}).get("vp-tunnel") != label:
            continue
        if lease is None or not matches_resource(vm, lease["name"], lease.get("id")):
            raise TunnelReservedError(
                f"Tunnel secret reserved by {vm['name']}. Choose a separate tunnel ID and secret."
            )
        found = True
    if lease is not None and not found:
        raise ValueError("Expected the leased instance in the tunnel reservations")


def select_image(cloud, kind, choice, source=None, *, with_tunnel=False):
    """Return the boot URL, seed revision and compatibility evidence for a launch."""
    for prefix in (
        "https://www.googleapis.com/compute/v1/",
        "https://compute.googleapis.com/compute/v1/",
    ):
        choice = choice.removeprefix(prefix)
    if choice in (DEFAULT[kind], IMAGES[kind]):
        return None, "", None
    if choice in DEFAULT.values():
        raise ValueError(f"Use --image {DEFAULT[kind]} on a {kind.upper()}")
    if kind == "gpu" and choice.startswith("projects/"):
        # Explicit provider image references are independent of the VP cache.
        return choice, "", None
    choice = choice.removeprefix(f"projects/{cloud.project}/global/images/")
    if choice.startswith(("projects/", "common-cu")):
        owner = "ubuntu-os-cloud" if kind == "cpu" else "deeplearning-platform-release"
        base = f"projects/{owner}/global/images/"
        name = choice.removeprefix(base)
        if not re.fullmatch(r"[a-z][a-z0-9-]{0,62}", name) or not (
            name.startswith("ubuntu-2404-")
            if kind == "cpu"
            else name.startswith("common-cu") and "-ubuntu-2404-nvidia-" in name
        ):
            raise ValueError(f"Expected a compatible {owner} image")
        image = cloud.call(
            "https://compute.googleapis.com/compute/v1/" + base + name, missing=True
        )
        if (
            not image
            or image.get("status") != "READY"
            or image.get("deprecated")
            or image.get("architecture", "X86_64") != "X86_64"
        ):
            raise ValueError("Image must be ready, current and x86-64")
        return image["selfLink"], "", None
    if kind == "gpu":
        if choice != "auto":
            raise ValueError("Choose cuda or a named Google Cloud image")
        if source and seed.MARKER in source.manifests:
            slug = project.project_slug(source.manifests)
            details = project.selection(
                cloud,
                slug,
                source.manifests,
                source.revision,
                source.bundle.parent / "source",
                with_tunnel=with_tunnel,
            )
            if details["link"] and details.get("cache_capable"):
                details.update(
                    cache_image=details["link"],
                    cache_image_id=details["image_id"],
                    cache_disk_gib=details["image_disk_gib"],
                    link=None,
                    boot_image=IMAGES["gpu"],
                    reason="Native CUDA boot + " + details["reason"],
                )
                return None, source.revision, details
            if details.get("expected") and source.recovery is None:
                details.update(
                    match="build",
                    image=details["expected"],
                    boot_image=IMAGES["gpu"],
                    reason="Build one verified CPU/GPU environment cache before allocating the native CUDA worker.",
                )
                return None, "", details
        return None, "", None
    details = None
    if source:
        slug = ""
        if all(key in source.manifests for key in project.MANIFESTS):
            try:
                slug = project.project_slug(source.manifests)
            except (KeyError, ValueError):
                pass
            else:
                details = project.selection(
                    cloud,
                    slug,
                    source.manifests,
                    source.revision,
                    source.bundle.parent / "source",
                    choice,
                    with_tunnel=with_tunnel,
                )
        if details is None:
            details = {
                "image": "Ubuntu 24.04",
                "project": source.name,
                "revision": source.revision,
                "link": None,
                "match": "fallback",
                "reason": "Missing or unsupported project image inputs.",
            }
        if (
            choice == "auto"
            and details.get("expected")
            and source.recovery is None
            and (
                seed.MARKER in source.manifests
                and details["match"] == "fallback"
                or details["match"] == "fallback"
                and not adjacent_viper(source)
            )
        ):
            details = dict(
                details,
                image=details["expected"],
                link=None,
                match="build",
                reason="Build a CPU image on two temporary VMs (builder and verifier), then launch the worker. VM, disk and image charges apply. Use --image ubuntu to skip the build.",
            )
        image = details["link"]
    elif choice == "auto":
        return None, "", None
    else:
        named = project.IMAGE_NAME.fullmatch(choice)
        slug = named["slug"] if named else choice
        image = project.selected(
            cloud, slug, name=choice if named else None, with_tunnel=with_tunnel
        )
    if choice != "auto" and (
        not image or choice not in (slug, image.rsplit("/", 1)[-1])
    ):
        raise ValueError(
            "No verified CPU image matches this selection. Use auto or ubuntu."
        )
    return image, details["revision"] if image and details else "", details


# A worker can launch another worker. Keep the runtime explicit so neither
# neighboring distributions nor extra files in the package travel to the VM.
_MODULES = (
    "__init__",
    "accounts",
    "autosave",
    "buckets",
    "cache_access",
    "cache_build",
    "cache_fill",
    "cache_launch",
    "cache_objects",
    "cache_recipe",
    "cache_refresh",
    "cache_retention",
    "cache_storage",
    "capacity_advisor",
    "catalog",
    "cli",
    "cloud",
    "config",
    "costs",
    "deploy_keys",
    "enrollment",
    "environment",
    "examples",
    "gcp_setup",
    "gateway_ssh",
    "git_access",
    "git_sync",
    "gpus",
    "handoff",
    "iap",
    "image_recipe",
    "images",
    "latency",
    "telemetry",
    "leases",
    "lifecycle",
    "locations",
    "metadata",
    "network",
    "nomenclature",
    "onboarding",
    "ownership",
    "preempt",
    "pricing",
    "progress",
    "project",
    "provision",
    "publisher",
    "receipt",
    "recovery",
    "regional",
    "restore",
    "runtime",
    "seed",
    "source_cache",
    "submission",
    "ssh_config",
    "peers",
    "transfer",
    "tunnel",
    "viper_setup",
    "worker",
    "worker_access",
    "workload",
)


def tools():
    """Return the installed runtime resources, relative to the worker root."""
    scripts = (
        *project.RECIPE,
        *project.TUNNEL_RECIPE,
        "install_lean.sh",
        "project_seed.sh",
        "cache_builder.Dockerfile",
        "cache_builder.py",
        "cache_install.py",
        "claim_cache.sh",
        "regional.sh",
        "continuation.sh",
        "sync_environment.sh",
        "worker.sh",
    )
    return sorted(
        [
            *(f"vp/{name}.py" for name in _MODULES),
            *(f"vp/scripts/{name}" for name in scripts),
            "vp/nat.yaml",
        ]
    )


def adjacent_viper(source):
    """Resolve the editable sibling from the same GitHub owner as the project."""
    if not source or "pyproject.toml" not in source.manifests:
        return None
    tool = tomllib.loads(source.manifests["pyproject.toml"].decode()).get("tool", {})
    dep = tool.get("uv", {}).get("sources", {}).get("viper-provenance")
    if not isinstance(dep, dict) or dep.get("path") != "../viper":
        return None
    pin = tool.get("vp", {}).get("viper-revision")
    if not isinstance(pin, str) or not re.fullmatch(r"[0-9a-f]{40}", pin):
        raise ValueError("Set tool.vp.viper-revision to the full VIPER commit")
    match = re.fullmatch(
        r"(https://github[.]com/|git@github[.]com:|ssh://git@github[.]com/)"
        r"([A-Za-z0-9-]+)/[A-Za-z0-9_.-]+",
        source.origin,
    )
    if not match or source.name == "viper":
        raise ValueError("Adjacent VIPER requires a GitHub project origin")
    return f"{match[1]}{match[2]}/viper.git", pin


def bundle_viper(directory, origin, pin):
    """Fetch the pinned commit on the launch host and ship only its history."""
    repo = directory / "viper.git"
    bundle = directory / "viper.bundle"
    subprocess.run(["git", "init", "--bare", "-q", repo], check=True)
    git = ["git", "-C", repo]
    if origin.startswith("https://") and shutil.which("gh"):
        git += ["-c", "credential.https://github.com.helper=!gh auth git-credential"]
    progress.run_git([*git, "fetch", "--progress", "--no-tags", origin, pin], repo)
    ref = "refs/heads/vp-viper"
    subprocess.run([*git, "update-ref", ref, pin], check=True)
    subprocess.run([*git, "bundle", "create", bundle.resolve(), ref], check=True)
    return bundle


def _add_bundle(archive, bundle):
    """Compress repeats across Git objects while keeping the original for builds."""
    size = bundle.stat().st_size
    if size >= 8 * 1024**2 and shutil.which("zstd"):
        with tempfile.TemporaryDirectory(dir=bundle.parent) as tmp:
            packed = Path(tmp) / (bundle.name + ".zst")
            result = subprocess.run(
                ["zstd", "-q", "-T2", "--long=28", "-o", packed, "--", bundle],
                check=False,
            )
            if result.returncode == 0 and packed.stat().st_size < size:
                archive.add(packed, arcname=packed.name, recursive=False)
                return
    archive.add(bundle, arcname=bundle.name, recursive=False)


def fetch_url(source):
    """Use only the exact published branch tip, including for a local checkout."""
    from urllib.parse import quote

    from .git_access import _github_slug, _probe

    slug = _github_slug(source.origin)
    if not slug:
        return None
    url = f"https://github.com/{slug}.git"
    ref = "refs/heads/" + source.branch
    try:
        tip = subprocess.run(
            ["git", "ls-remote", "--refs", "--", url, ref],
            env={
                "PATH": os.environ["PATH"],
                "GIT_CONFIG_NOSYSTEM": "1",
                "GIT_CONFIG_GLOBAL": os.devnull,
                "GIT_TERMINAL_PROMPT": "0",
            },
            cwd="/",
            stdin=subprocess.DEVNULL,
            capture_output=True,
            timeout=10,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired):
        tip = None
    if tip is not None and tip.returncode == 0:
        return (
            url if tip.stdout.strip() == f"{source.revision}\t{ref}".encode() else None
        )
    # Private refs are invisible to anonymous HTTPS. Verify them with the
    # launcher's GitHub login, but let the worker use only its own deploy key.
    revision, _ = _probe(
        None,
        "gh",
        "api",
        "--hostname",
        "github.com",
        f"repos/{slug}/git/ref/heads/{quote(source.branch, safe='/')}",
        "--jq",
        ".object.sha",
    )
    return f"git@github.com:{slug}.git" if revision == source.revision else None


def package(directory, source=None):
    """Ship the selected transport and any recovery inputs for this launch."""
    output = directory / "worker.tar"
    with tarfile.open(output, "w") as archive:
        for name in tools():
            path = ROOT / name
            if path.resolve() != path or not path.is_file():
                raise ValueError(f"Missing or unsafe worker resource: {name}")
            archive.add(path, arcname=name, recursive=False)
        if source:
            if source.runtime is not None:
                if (
                    source.cached_source is not None
                    or source.fetch_url is not None
                    or source.recovery is not None
                    or source.runtime.get("revision") != source.revision
                    or type(source.runtime.get("exact")) is not bool
                ):
                    raise ValueError("Unexpected source transport or runtime revision")
                marker = directory / "runtime.json"
                marker.write_text(json.dumps(source.runtime, allow_nan=False))
                archive.add(marker, arcname=marker.name, recursive=False)
            elif source.cached_source:
                marker = directory / "source.json"
                marker.write_text(json.dumps(source.cached_source))
                archive.add(marker, arcname=marker.name, recursive=False)
            elif source.fetch_url:
                marker = directory / "source.url"
                marker.write_text(source.fetch_url)
                archive.add(marker, arcname=marker.name, recursive=False)
            else:
                _add_bundle(archive, ensure_source_bundle(source))
            sibling = adjacent_viper(source)
            if sibling and source.runtime is None:
                _add_bundle(archive, bundle_viper(directory, *sibling))
            if source.recovery is not None:
                if source.recovery.is_symlink() or not source.recovery.is_file():
                    raise ValueError("Expected a regular recovery archive")
                archive.add(source.recovery, arcname="recovery.tar.gz", recursive=False)
    return output


def install(
    host,
    archive,
    source,
    *,
    cloud,
    seed,
    match,
    verbose=False,
    tunnel=None,
    bare_bucket=None,
    minimal=False,
):
    """Install the payload via IAP using the VM's attached identity for nested work."""
    vm, ssh, flags = host
    args = [config.render_for_worker(cloud.settings), vm["model"], str(int(seed))]
    if source:
        args += [
            source.name,
            source.branch,
            source.revision,
            source.origin,
            source.user_name,
            source.user_email,
            match,
            source.bucket or "",
        ]
        sibling = adjacent_viper(source)
        if sibling:
            args.extend(sibling)
    elif bare_bucket:
        args += ["", bare_bucket]
    exact_seed = bool(
        source and match == "exact" and PROJECT_SEED_MARKER in source.manifests
    )
    runtime_env = ""
    if source and source.runtime is not None:
        if (
            tunnel
            or not vm.get("network", {}).get("private_google_access")
            or vm["zone"].rsplit("-", 1)[0] != source.runtime["region"]
            or not vm["name"].startswith(f"vp-{source.runtime['kind']}-")
            or (source.runtime["exact"] and not exact_seed)
        ):
            raise ValueError("Regional runtime differs from the private worker lease")
        runtime_env = (
            "VP_RUNTIME=exact " if source.runtime["exact"] else "VP_RUNTIME=regional "
        )
    stage_env = ""
    if stage := vm.get("handoff"):
        cpu = stage["service_account"]
        project_id = cpu.split("@")[1].split(".")[0]
        resources = {
            "VP_STAGE_BUCKET": stage["bucket"],
            "VP_STAGE_REPOSITORY": stage["repository"],
            "VP_STAGE_SUBMITTED": "1" if stage.get("submitted") else "0",
            "VP_STAGE_CPU": f"projects/{project_id}/serviceAccounts/{quote(cpu)}",
            "VP_STAGE_SECRET": stage["token_secret"].rsplit("/versions/", 1)[0],
        }
        stage_env = "".join(
            f"{key}={shlex.quote(value)} " for key, value in resources.items()
        )
    command = (
        f'set -eu; test "$(hostname -s)" = {shlex.quote(vm["name"])}; '
        'umask 077; mkdir -p "$HOME/tools"; mkdir "$HOME/tools/vp"; '
        'cd "$HOME/tools/vp"; tar -xf -; '
        f"VP_SCP={int(minimal)} VP_VERBOSE={int(verbose)} "
        + runtime_env
        + ("VP_REQUIRE_OFFLINE=1 " if exact_seed or runtime_env else "")
        + ("VP_CACHE_DISK=1 " if vm.get("cache_image") else "")
        + stage_env
        + (
            "VP_TUNNEL_RESOURCE="
            + shlex.quote(tunnel)
            + " VP_TUNNEL_INSTANCE="
            + shlex.quote(str(vm["id"]))
            + " "
            if tunnel
            else ""
        )
        + "bash vp/scripts/worker.sh "
        + shlex.join(args)
    )
    progress.stage(
        "Installing worker tools and project" if source else "Installing worker tools"
    )
    bucket = source.bucket if source else bare_bucket
    if bucket:
        command += (
            " && /usr/bin/python3 -IB vp/preempt.py --check-bucket "
            + shlex.quote(bucket)
        )
    manifest = source.manifests.get("pyproject.toml") if source else None
    options = (
        tomllib.loads(manifest.decode()).get("tool", {}).get("vp", {})
        if manifest
        else {}
    )
    with archive.open("rb") as stream:
        return progress.run_setup(
            [*ssh, "--command=" + command, *flags],
            stdin=stream,
            timeout=(
                3600
                if options.get("hydrate") is True
                and vm["name"].startswith("vp-cpu-")
                and not minimal
                else 1200
            ),
            verbose=verbose,
        )
