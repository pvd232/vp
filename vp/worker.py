"""Pin Git inputs locally, choose an image and reconstruct the checkout over IAP."""

import hashlib
import json
import re
import shlex
import shutil
import subprocess
import tarfile
import tomllib
from dataclasses import dataclass, replace
from pathlib import Path
from urllib.parse import quote

from . import config, progress, project
from .cloud import instances
from .environment import viper_bucket, viper_settings, workspace_disk_gib
from .leases import IMAGES, matches_resource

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
    checkout: Path
    manifests: dict[str, bytes]
    bucket: str | None = None
    dirty: bool = False
    user_name: str = ""
    user_email: str = ""
    recovery: dict | None = None
    viper_manifest: bytes | None = None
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


def _project(value, branch):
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
    return path, name


def _github_helper(path):
    if (
        isinstance(path, str)
        and path.startswith("https://github.com/")
        and shutil.which("gh")
    ):
        return ("credential.https://github.com.helper", "!gh auth git-credential")


def _git_command(path):
    if helper := _github_helper(path):
        return ["git", "-c", "=".join(helper)]
    return ["git"]


def _remote_tip(path, branch, directory):
    """Resolve only an advertised branch, never a tag or a local tracking ref."""
    from .git_access import _probe

    ref = "refs/heads/" + branch if branch else "HEAD"
    output, error = _probe(
        directory, *_git_command(path), "ls-remote", "--symref", "--", path, ref
    )
    if output is None:
        raise ValueError(f"Cannot verify the GitHub branch. {error}")
    revision = None
    for line in output.splitlines():
        value, _, key = line.partition("\t")
        if key != ref:
            continue
        if not branch and value.startswith("ref: refs/heads/"):
            branch = value.removeprefix("ref: refs/heads/")
        elif re.fullmatch("[0-9a-f]{40}", value):
            revision = value
    if not branch or not revision:
        raise ValueError("Select a branch instead of a tag or detached commit")
    return branch, revision


def preview(value, branch, directory, *, forecast=False):
    """Read a selected commit without cloning the project or moving local refs."""
    path, name = _project(value, branch)
    if isinstance(path, Path):
        return _branch(path, name, path, branch, forecast=forecast)

    from .git_access import _github_slug

    if not _github_slug(path):
        raise ValueError("Expected a pinned GitHub project")
    branch, revision = _remote_tip(path, branch, directory)
    repo = _reference(name, path)
    if (
        repo is None
        or subprocess.run(
            [
                "git",
                "--no-replace-objects",
                "-C",
                repo,
                "cat-file",
                "-e",
                revision + "^{commit}",
            ],
            capture_output=True,
            check=False,
        ).returncode
    ):
        # Keep large blobs out of the preview. A named remote lets Git read
        # oversized manifests on demand inside this temporary bare repo.
        repo = directory / "source"
        subprocess.run(["git", "init", "--bare", "-q", repo], check=True)
        git = ["git", "-C", repo]
        subprocess.run([*git, "remote", "add", "origin", path], check=True)
        if helper := _github_helper(path):
            subprocess.run([*git, "config", "--local", *helper], check=True)
        progress.run_git(
            [
                *git,
                "fetch",
                "--depth=1",
                "--filter=blob:limit=64k",
                "--no-tags",
                "--no-recurse-submodules",
                "--",
                "origin",
                revision,
            ],
            repo,
        )
    return _source(path, name, repo, branch, revision, preview=True, forecast=forecast)


def prepare(value, branch, directory):
    """Freeze full launch history without copying local edits or credentials."""
    path, name = _project(value, branch)
    local = isinstance(path, Path)
    repo = directory / "source"
    clone = _git_command(path)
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

    return _branch(path, name, repo, branch)


def _branch(path, name, repo, branch, *, forecast=False):
    if branch and path == repo:
        ref = "refs/heads/" + branch
    else:
        ref = subprocess.run(
            ["git", "-C", repo, "symbolic-ref", "-q", "HEAD"],
            text=True,
            capture_output=True,
            check=False,
        ).stdout.strip()
    if not ref.startswith("refs/heads/") or branch and ref != "refs/heads/" + branch:
        raise ValueError("Select a branch instead of a tag or detached commit")
    git = ["git", "--no-replace-objects", "-C", repo]
    revision = subprocess.run(
        [*git, "show-ref", "--hash", "--verify", ref],
        text=True,
        capture_output=True,
        check=False,
    ).stdout.strip()
    if not revision:
        raise ValueError("Select a branch instead of a tag or detached commit")
    if (
        subprocess.check_output([*git, "rev-parse", "--is-shallow-repository"]).strip()
        != b"false"
    ):
        raise ValueError("Use a full checkout to preserve project history")
    return _source(
        path,
        name,
        repo,
        ref.removeprefix("refs/heads/"),
        revision,
        preview=path == repo,
        forecast=forecast,
    )


def _source(path, name, repo, branch, revision, *, preview=False, forecast=False):
    def git(*args):
        return subprocess.check_output(
            ["git", "--no-replace-objects", "-C", repo, *args]
        )

    local = isinstance(path, Path)
    origin = (
        credential_free_remote(_config(path, "remote.origin.url")) if local else path
    )
    # Forecasts use only committed inputs. Walking a large or cloud-backed
    # working tree can cost more than all the placement requests combined.
    dirty = local and not forecast and bool(
        subprocess.check_output(
            [
                "git",
                "--no-optional-locks",
                "--no-replace-objects",
                "-C",
                path,
                "status",
                "--porcelain",
                "--untracked-files=normal",
                "--ignore-submodules=none",
            ]
        )
    )
    paths = git("ls-tree", "--name-only", revision).decode().splitlines()
    manifests = {
        key: git("show", f"{revision}:{key}")
        for key in (("pyproject.toml",) if forecast else project.MANIFESTS)
        if key in paths
    }
    identity = path if local else repo
    return Source(
        name,
        branch,
        revision,
        origin,
        repo,
        manifests,
        bucket=viper_bucket(repo, revision),
        viper_manifest=git("show", f"{revision}:viper.toml")
        if "viper.toml" in paths
        else None,
        dirty=dirty,
        user_name="" if preview else _config(identity, "user.name"),
        user_email="" if preview else _config(identity, "user.email"),
    )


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


def image_architecture(image):
    """Google omits the architecture on some x86 CUDA Ubuntu releases."""
    if "architecture" not in image and re.fullmatch(
        r"common-cu[0-9]+-ubuntu-2404-nvidia-[0-9]+-v[0-9]{8}", image.get("name", "")
    ):
        return "X86_64"
    return image.get("architecture")


def select_image(cloud, kind, choice, source=None):
    """Resolve a system image without consulting project dependency history."""
    for prefix in (
        "https://www.googleapis.com/compute/v1/",
        "https://compute.googleapis.com/compute/v1/",
    ):
        choice = choice.removeprefix(prefix)
    default = choice in ("auto", DEFAULT[kind], IMAGES[kind])
    if default and source is None:
        return None, None
    if (
        not default
        and kind == "gpu"
        and source is None
        and choice.startswith("projects/")
    ):
        return choice, None

    owner = "ubuntu-os-cloud" if kind == "cpu" else "deeplearning-platform-release"
    base = f"projects/{owner}/global/images/"
    pattern = (
        r"ubuntu-2404-[a-z0-9-]+"
        if kind == "cpu"
        else r"common-cu[0-9]+-ubuntu-2404-nvidia-[0-9]+-v[0-9]{8}"
    )
    path = (
        IMAGES[kind]
        if default
        else choice
        if choice.startswith("projects/")
        else base + choice
    )
    name = path.removeprefix(base)
    if not path.startswith(base) or not default and not re.fullmatch(pattern, name):
        raise ValueError(f"Expected a compatible {owner} image")
    image = cloud.call(
        "https://compute.googleapis.com/compute/v1/" + path, missing=True
    )
    if (
        not image
        or image.get("status") != "READY"
        or image.get("deprecated")
        or image_architecture(image) != "X86_64"
        or not re.fullmatch("[0-9]+", image.get("id", ""))
        or not re.fullmatch(pattern, image.get("name", ""))
        or (
            name.startswith("family/")
            and image.get("family") != name.removeprefix("family/")
        )
        or (not name.startswith("family/") and image["name"] != name)
    ):
        raise ValueError("Image must be ready, current and x86-64")
    pinned = base + image["name"]
    if source is None:
        return pinned, None
    return pinned, {
        "image": image["name"],
        "image_id": image["id"],
        "match": "system",
        "reason": "Verified system image for regional runtime",
    }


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
    "forecast_storage",
    "preview_cache",
    "cache_objects",
    "cache_recipe",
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
    "runtime_inputs",
    "cache_transport",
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
        "desktop-commander.package-lock.json",
        "tunnel_tools.py",
        "install_uv.sh",
        "install_lean.sh",
        "cache_builder.Dockerfile",
        "cache_builder.py",
        "cache_install.py",
        "cache_tools.py",
        "regional.sh",
        "continuation.sh",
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


def _manifest(source):
    """No project can bypass regional admission through another transport."""
    plan = source.runtime
    if (
        not plan
        or plan.keys() != {"kind", "region", "revision", "layers"}
        or plan["revision"] != source.revision
        or not {"source", "python", "tools"} <= plan["layers"].keys()
    ):
        raise ValueError(
            "Expected a complete regional manifest at the selected revision"
        )
    return plan


def package(directory, source=None):
    """Ship tools and immutable descriptors. All archive bytes stay in the cloud."""
    output = directory / "worker.tar"
    with tarfile.open(output, "w") as archive:
        for name in tools():
            path = ROOT / name
            if path.resolve() != path or not path.is_file():
                raise ValueError(f"Missing or unsafe worker resource: {name}")
            archive.add(path, arcname=name, recursive=False)
        if source:
            descriptors = {"runtime.json": _manifest(source)}
            if source.recovery is not None:
                descriptors["recovery.json"] = source.recovery
            for filename, descriptor in descriptors.items():
                marker = directory / filename
                marker.write_text(json.dumps(descriptor, allow_nan=False))
                archive.add(marker, arcname=filename, recursive=False)
    return output


def install(
    host,
    archive,
    source,
    *,
    cloud,
    verbose=False,
    tunnel=None,
    bare_bucket=None,
    minimal=False,
):
    """Install the payload via IAP using the VM's attached identity for nested work."""
    vm, ssh, flags = host
    args = [config.render_for_worker(cloud.settings), vm["model"]]
    if source:
        args += [
            source.name,
            source.branch,
            source.revision,
            source.origin,
            source.user_name,
            source.user_email,
            source.bucket or "",
        ]
        sibling = adjacent_viper(source)
        if sibling:
            args.extend(sibling)
    elif bare_bucket:
        args += ["", bare_bucket]
    if source:
        plan = _manifest(source)
        if (
            tunnel
            or not vm.get("network", {}).get("private_google_access")
            or vm["zone"].rsplit("-", 1)[0] != plan["region"]
            or not vm["name"].startswith(f"vp-{plan['kind']}-")
        ):
            raise ValueError("Regional runtime differs from the private worker lease")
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
