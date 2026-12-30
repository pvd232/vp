"""Provision private VIPER storage and a tested, project-specific CPU image."""

import hashlib
import io
import json
import os
import re
import subprocess
import tarfile
import tempfile
import time
import tomllib
from contextlib import contextmanager, suppress
from datetime import UTC, datetime, timedelta
from pathlib import Path
from urllib.parse import urlencode

from . import image_recipe, metadata, progress, seed
from .capacity_advisor import Request, plan
from .cloud import ApiError, error_message
from .environment import valid_bucket_name
from .leases import IMAGES, admit, release

SCRIPTS = Path(__file__).resolve().with_name("scripts")
STORAGE = "https://storage.googleapis.com/storage/v1/b"
RECOVERY_PERMISSIONS = (
    "storage.buckets.get",
    "storage.objects.get",
    "storage.objects.create",
    "storage.objects.list",
)
DEBIAN = "projects/debian-cloud/global/images/family/debian-12"
MANIFESTS = ("pyproject.toml", "uv.lock", ".python-version")
RECIPE = (
    "build_image.sh",
    "claim_image.sh",
    "install_uv.sh",
    "build_tools.sh",
    "check_image.sh",
)
TUNNEL_RECIPE = (
    "check_tunnel.sh",
    "tunnel_tools.py",
    "desktop-commander.package-lock.json",
)
SLUG = r"[a-z][a-z0-9-]{0,27}"
IMAGE_NAME = re.compile(rf"(?P<family>vp-(?P<slug>{SLUG})-cpu)-[0-9a-f]{{16}}")


class ProjectIdentityError(RuntimeError):
    """The selected project's number could not be established."""


def project_number(cloud):
    """Use verified VM identity on workers and Resource Manager elsewhere."""
    worker = cloud.service_account and cloud.account == cloud.service_account
    try:
        if worker:
            return metadata.worker_project_number(cloud)
        info = cloud.call(
            f"https://cloudresourcemanager.googleapis.com/v1/projects/{cloud.project}"
        )
        number = str(info["projectNumber"])
        if not number.isascii() or not number.isdecimal():
            raise ValueError("Invalid project number")
        return number
    except (OSError, RuntimeError, KeyError, TypeError, ValueError) as error:
        source = "VM metadata" if worker else "Cloud Resource Manager"
        raise ProjectIdentityError(
            f"Could not verify project {cloud.project} through {source}. {error}"
        ) from error


def bucket(cloud, name, *, labels=None):
    """Create a missing private VIPER bucket and verify its ownership and policy."""
    if not valid_bucket_name(name):
        raise ValueError("Expected a GCS bucket name in viper.toml")
    owner = project_number(cloud)
    url = f"{STORAGE}/{name}"
    info = cloud.call(url, missing=True)
    if info is None:
        try:
            cloud.call(
                f"{STORAGE}?project={cloud.project}",
                "POST",
                {
                    "name": name,
                    "location": "US",
                    **({"labels": labels} if labels else {}),
                    "storageClass": "STANDARD",
                    "iamConfiguration": {
                        "uniformBucketLevelAccess": {"enabled": True},
                        "publicAccessPrevention": "enforced",
                    },
                    "softDeletePolicy": {"retentionDurationSeconds": "604800"},
                },
            )
        except ApiError as error:
            if error.status != 409:
                raise
        info = cloud.call(url)
    verify_bucket(name, info, owner)
    return info


def missing_permissions(cloud, url):
    """Check effective recovery permissions for the attached worker."""
    query = urlencode({"permissions": RECOVERY_PERMISSIONS}, doseq=True)
    granted = cloud.call(f"{url}/iam/testPermissions?{query}")
    return sorted(set(RECOVERY_PERMISSIONS) - set(granted.get("permissions", [])))


def check_recovery_bucket(cloud, name, *, worker=False):
    """Check the committed destination before provisioning and again on the VM."""
    if not valid_bucket_name(name):
        raise ValueError("Invalid bucket in viper.toml")
    url = f"{STORAGE}/{name}"
    try:
        info = cloud.call(url)
    except ApiError as error:
        if error.status not in (403, 404):
            raise
        raise RuntimeError(
            f"{cloud.account} cannot verify gs://{name} (HTTP {error.status}). "
            f"Select the bucket's project or commit a viper.toml destination "
            f"owned by {cloud.project}."
        ) from error
    owner = metadata.worker_project_number(cloud) if worker else project_number(cloud)
    verify_bucket(name, info, owner)
    if worker and (missing := missing_permissions(cloud, url)):
        raise RuntimeError(f"Worker lacks {', '.join(missing)} on gs://{name}")


def verify_bucket(name, info, owner):
    """Reject foreign buckets and destinations without enforced public access prevention."""
    policy = info.get("iamConfiguration", {})
    if (
        not valid_bucket_name(name)
        or not owner
        or str(info.get("projectNumber")) != str(owner)
        or info.get("name") != name
        or not policy.get("uniformBucketLevelAccess", {}).get("enabled")
        or policy.get("publicAccessPrevention") != "enforced"
    ):
        raise ValueError(
            f"Unsafe or foreign bucket gs://{name}. Check ownership and access settings."
        )


def project_slug(files):
    """Normalize the committed project name for a CPU image family."""
    missing = [key for key in MANIFESTS if key not in files]
    if missing:
        raise ValueError("CPU images require committed files: " + ", ".join(missing))
    metadata = tomllib.loads(files["pyproject.toml"].decode()).get("project")
    name = metadata.get("name") if isinstance(metadata, dict) else None
    if not name or not isinstance(name, str):
        raise ValueError("Set project.name in pyproject.toml to build a CPU image")
    slug = re.sub("[-_.]+", "-", name.lower())
    if not re.fullmatch(SLUG, slug):
        raise ValueError("Unsupported project name for image family")
    return slug


def _family(slug):
    if not re.fullmatch(SLUG, slug):
        raise ValueError("Invalid image project")
    return f"vp-{slug}-cpu"


def payload(files):
    """Build the tar archive used both for content hashing and for transfer."""
    stream = io.BytesIO()
    with tarfile.open(fileobj=stream, mode="w") as archive:
        for path, content in files.items():
            item = tarfile.TarInfo(path)
            item.size = len(content)
            archive.addfile(item, io.BytesIO(content))
    return stream.getvalue()


@contextmanager
def machine(cloud, region, *, base=None, image=None, nat=None, machine_type=None):
    """Release each temporary builder or verifier even if SSH or setup fails."""
    req = Request(
        "cpu",
        "STANDARD",
        1800,
        region,
        image=DEBIAN if base else image,
        build_source=base,
        test_image=image is not None,
        nat=nat or cloud.settings.nat,
        machine_type=machine_type,
    )
    role = "image builder" if base else "image verifier"
    vm = admit(cloud, req, plan(cloud, req))
    try:
        print(f"Temporary {role}  {vm['name']} in {vm['zone']}", flush=True)
        yield connection(cloud, vm)
    finally:
        release(cloud, vm["name"])
        print(f"Released {role}  {vm['name']} and its disks", flush=True)


def verify_gpu_cache(
    cloud, source, region, directory, *, verbose=False, kind="gpu", with_tunnel=False
):
    """Exercise cache-disk worker setup without changing aliases or restoring data."""
    from dataclasses import replace

    from . import worker

    _, _, choice = worker.select_image(
        cloud, "gpu", "auto", source, with_tunnel=with_tunnel
    )
    if not choice or not choice.get("cache_image") or choice["match"] != "exact":
        raise ValueError("Build a verified project environment image first")
    source = replace(source, bucket=None, fetch_url=None, recovery=None)
    archive = worker.package(directory, source)
    req = Request(
        kind,
        "STANDARD",
        1200,
        region,
        test_image=True,
        nat=cloud.settings.nat,
        cache_image=choice["cache_image"],
        cache_image_id=choice["cache_image_id"],
        cache_disk_gib=choice["cache_disk_gib"],
    )
    vm = admit(cloud, req, plan(cloud, req))
    try:
        print(
            f"Temporary {kind.upper()} cache verifier {vm['name']} in {vm['zone']}",
            flush=True,
        )
        host = connection(cloud, vm)
        worker.install(
            host,
            archive,
            source,
            cloud=cloud,
            seed=True,
            match=choice["match"],
            verbose=verbose,
            minimal=True,
        )
        _, ssh, flags = host
        progress.stage(
            "Verifying offline locked environment"
            + (" and CUDA arithmetic" if kind == "gpu" else "")
        )
        command = (
            'set -eu; cd "$HOME/projects/' + source.name + '"; '
            'test -L .venv; test "$(realpath .venv)" = /mnt/vp-cache/opt/vp-seed/environment; '
            'test "$(findmnt -n -o TARGET -T "$(realpath .venv)")" = /mnt/vp-cache; '
            'export PATH="$HOME/.local/bin:$PATH" UV_OFFLINE=1 UV_PYTHON_DOWNLOADS=never; '
            'for tool in git rsync curl zstd uv; do "$HOME/.local/bin/$tool" --version >/dev/null; done; '
            "uv sync --locked --offline; uv pip check --python .venv/bin/python; "
        )
        if kind == "gpu":
            command += (
                "nvidia-smi --query-gpu=name,driver_version,memory.total --format=csv; "
            )
            import shlex

            smoke = (
                "import importlib.util\n"
                'if importlib.util.find_spec("torch"):\n'
                " import torch\n"
                " assert torch.cuda.is_available()\n"
                ' assert torch.ones((16,16), device="cuda").sum().item() == 256\n'
                " print(torch.__version__, torch.version.cuda, torch.cuda.get_device_name())\n"
            )
            command += ".venv/bin/python -c " + shlex.quote(smoke)
        subprocess.run([*ssh, "--command=" + command, *flags], check=True, timeout=180)
        print(
            f"Verified {kind.upper()} cache"
            + (" and CUDA arithmetic" if kind == "gpu" else ""),
            flush=True,
        )
    finally:
        release(cloud, vm["name"])
        print(
            f"Released {kind.upper()} cache verifier {vm['name']} and its disks",
            flush=True,
        )


def ssh_route(cloud, vm):
    """Build the IAP route for the resolved account, project and VM."""
    ssh = [
        "gcloud",
        "compute",
        "ssh",
        vm["name"],
        "--quiet",
        "--tunnel-through-iap",
        f"--project={cloud.project}",
        f"--account={cloud.account}",
        f"--zone={vm['zone']}",
    ]
    flags = ["--", "-a", "-T", "-o", "BatchMode=yes", "-o", "ConnectTimeout=20"]
    return ssh, flags


@contextmanager
def multiplex():
    """Keep the authenticated SSH transport private to one launch."""
    with tempfile.TemporaryDirectory(prefix="dg-", dir="/tmp") as directory:
        path = str(Path(directory) / "ssh")
        try:
            yield path
        finally:
            if Path(path).exists():
                with suppress(OSError, subprocess.TimeoutExpired):
                    subprocess.run(
                        ["ssh", "-S", path, "-O", "exit", "localhost"],
                        capture_output=True,
                        check=False,
                        timeout=5,
                    )


def connection(cloud, vm, *, control_path=None):
    """Wait for IAP SSH readiness and return the worker command components."""
    ssh, flags = ssh_route(cloud, vm)
    if control_path is not None:
        flags.extend(
            [
                "-o",
                "ControlMaster=auto",
                "-o",
                "ControlPersist=60",
                "-o",
                f"ControlPath={control_path}",
            ]
        )
    progress.stage("Waiting for SSH through IAP")
    # A long connect timeout just delays observing a boot that became ready.
    # Retain a generous retry window and use the original route for real work.
    probe_flags = [
        "ConnectTimeout=5" if flag == "ConnectTimeout=20" else flag for flag in flags
    ]
    deadline = time.monotonic() + 240
    for attempt in range(1, 31):
        progress.detail(f"attempt {attempt}/30")
        test = subprocess.run(
            [*ssh, "--command=true", *probe_flags],
            check=False,
            capture_output=True,
            timeout=60,
        )
        if not test.returncode:
            break
        if any(
            m in test.stderr
            for m in (
                b"Required 'compute.",
                b"PERMISSION_DENIED",
                b"Reauthentication failed",
                b"cannot prompt during non-interactive execution",
            )
        ):
            raise RuntimeError(test.stderr.decode(errors="replace")[-800:])
        if b"4033" in test.stderr:
            raise RuntimeError(
                f"IAP denied SSH for {cloud.account} in {cloud.project}."
            )
        if time.monotonic() >= deadline:
            raise TimeoutError("IAP SSH did not become ready within 240 seconds")
        time.sleep(1)
    else:
        raise RuntimeError(test.stderr.decode(errors="replace")[-800:])
    return vm, ssh, flags


def recipe_inputs():
    """Keep default plans offline. An explicit pin can select a newer release."""
    pin = os.environ.get("VP_IMAGE_RECIPE", image_recipe.DEFAULT)
    names = RECIPE + TUNNEL_RECIPE
    if pin == image_recipe.DEFAULT:
        inputs = {name: (SCRIPTS / name).read_bytes() for name in names}
    else:
        inputs = image_recipe.fetch(pin)
    if set(inputs) != set(names) or hashlib.sha256(payload(inputs)).hexdigest() != pin:
        raise ValueError("Image recipe differs from its published version")
    return pin, inputs


def project_recipe():
    """Trust only the source-bound extension bundled with this runtime."""
    return {
        "seed.py": Path(seed.__file__).read_bytes(),
        "project_seed.sh": (SCRIPTS / "project_seed.sh").read_bytes(),
        "install_lean.sh": (SCRIPTS / "install_lean.sh").read_bytes(),
    }


def bootstrap(files, archives=None, *, offline=False):
    """Send only private manifests and the verifier through IAP."""
    pin, inputs = recipe_inputs()
    tunnel = "check_python.sh" in files
    names = RECIPE + TUNNEL_RECIPE if tunnel else RECIPE
    private = {key: files[key] for key in MANIFESTS}
    expected = {key: inputs[key] for key in RECIPE}
    if tunnel:
        expected = tunnel_files(expected)
    if seed.MARKER in files:
        private[seed.MARKER] = files[seed.MARKER]
        expected.update(project_recipe())
    if files != {**private, **expected}:
        raise ValueError("Image recipe changed after planning")
    if offline:
        # The launcher already authenticated these bytes. The fresh verifier
        # must be able to run without reaching the recipe or source hosts.
        private.update({key: inputs[key] for key in names})
        setup = ""
    else:
        private["image_recipe.py"] = Path(image_recipe.__file__).read_bytes()
        setup = f"python3 -IB image_recipe.py {pin} {' '.join(names)}; "
    if tunnel:
        setup += (
            "mv check_image.sh check_python.sh; mv check_tunnel.sh check_image.sh; "
        )
    if seed.MARKER in files:
        required = {"build-source.json"}
        if (
            offline
            or not archives
            or "url" not in json.loads(archives.get("build-source.json", b"{}"))
        ):
            if archives and "source.json" in archives:
                from . import source_cache
                required.add("source.json")
                private["source_cache.py"] = Path(source_cache.__file__).read_bytes()
                setup += "python3 -IB source_cache.py source.json source.bundle; "
            else:
                required.add("source.bundle")
        if json.loads(files[seed.MARKER])["viper_revision"]:
            required.add("viper.bundle")
        if not archives or set(archives) != required:
            raise ValueError("Missing private image build sources")
        if offline and "url" in json.loads(archives["build-source.json"]):
            raise ValueError("Offline verification requires a bundled checkout")
        private.update(project_recipe(), **archives)
        if not offline:
            setup += "bash project_seed.sh prepare; "
        setup += (
            "mv check_image.sh base_check_image.sh; mv project_seed.sh check_image.sh; "
        )
    return payload(private), setup


def run_remote(host, files, script, *, verbose=False, archives=None):
    """Stream the declared payload to a dedicated image worker over IAP."""
    progress.stage(
        "Preparing Ubuntu, Python and locked dependencies"
        if script == "build_image.sh"
        else "Checking dependencies offline on a fresh boot"
    )
    archive_data, setup = bootstrap(
        files, archives, offline=script == "check_image.sh" and seed.MARKER in files
    )
    vm, ssh, flags = host
    command = (
        f'set -eu; test "$(hostname -s)" = {vm["name"]}; '
        'work=$(mktemp -d); cd "$work"; tar -xf -; ' + setup + "bash " + script
    )
    with tempfile.TemporaryFile() as archive:
        archive.write(archive_data)
        archive.seek(0)
        progress.run_setup(
            [*ssh, "--command=" + command, *flags],
            stdin=archive,
            verbose=verbose,
            timeout=1200,
        )
    print(
        "Image disk ready"
        if script == "build_image.sh"
        else "Offline dependency check passed",
        flush=True,
    )


def operation(cloud, url, body):
    """Wait for a global image write and surface provider errors."""
    progress.stage(
        "Marking the image verified"
        if url.endswith("/setLabels")
        else "Creating the CPU image"
    )
    result = cloud.wait("/global", cloud.call(url, "POST", body))
    if "error" in result:
        raise RuntimeError(error_message(result["error"]))


def create(
    cloud, region, base, files, name, family, *, nat=None, verbose=False, archives=None
):
    """Publish the verified source disk as an image pending a fresh boot check."""
    builder = {"machine_type": "e2-standard-8"} if archives else {}
    with machine(cloud, region, base=base["selfLink"], nat=nat, **builder) as host:
        vm = host[0]
        run_remote(host, files, "build_image.sh", verbose=verbose, archives=archives)
        disk = cloud.call(f"/zones/{vm['zone']}/disks/{vm['name']}-target")
        if (
            disk["id"] != vm["target_id"]
            or disk["sourceImageId"] != base["id"]
            or len(disk["users"]) != 1
            or not disk["users"][0].endswith("/instances/" + vm["name"])
        ):
            raise RuntimeError("Unexpected image source")
        print(f"Creating {name} from unmounted Ubuntu disk", flush=True)
        operation(
            cloud,
            "/global/images?forceCreate=true",
            {
                "sourceDisk": disk["selfLink"],
                "name": name,
                "family": family,
                "labels": {"managed-by": "vp", "verified": "no"},
                "guestOsFeatures": base["guestOsFeatures"],
            },
        )


def managed(image):
    """Check ownership and ensure the managed image name agrees with its family."""
    name = IMAGE_NAME.fullmatch(image.get("name", ""))
    return bool(
        name
        and image.get("family") == name["family"]
        and image.get("labels", {}).get("managed-by") == "vp"
    )


def matches(image, family=None):
    """Check that an image belongs to the expected managed family and is usable."""
    return (
        image is not None
        and managed(image)
        and (family is None or image.get("family") == family)
        and image.get("status") == "READY"
        and image.get("architecture", "X86_64") == "X86_64"
        and not image.get("deprecated")
    )


def _selectable(image, family, with_tunnel):
    return (
        matches(image, family)
        and image["labels"].get("verified") == "yes"
        and (with_tunnel or image["labels"].get("tunnel") != "yes")
    )


def selected(cloud, slug, *, name=None, with_tunnel=False):
    """Resolve a family or exact image for a bare CPU launch."""
    family = _family(slug)
    if name is not None:
        match = IMAGE_NAME.fullmatch(name)
        if not match or match["family"] != family:
            raise ValueError("Expected an exact image name in this family")
        candidates = [cloud.call("/global/images/" + name, missing=True)]
    else:
        candidates = inventory(cloud)
    for image in candidates:
        if _selectable(image, family, with_tunnel) and (
            name is None or image["name"] == name
        ):
            return image["selfLink"]
    return None


def tunnel_files(files):
    """Wrap the ordinary seed check for a CPU image with cached tunnel tools."""
    _, inputs = recipe_inputs()
    extra = {path: inputs[path] for path in TUNNEL_RECIPE}
    return {
        **files,
        "check_python.sh": files["check_image.sh"],
        "check_image.sh": extra.pop("check_tunnel.sh"),
        **extra,
    }


def image_spec(cloud, slug, manifests, *, with_tunnel=False):
    """Read only the ordered, immutable inputs used to create a CPU image."""
    family = _family(slug)
    try:
        files = {key: manifests[key] for key in MANIFESTS}
    except KeyError as error:
        raise ValueError(f"Missing committed image input {error.args[0]}") from None
    _, inputs = recipe_inputs()
    files.update({path: inputs[path] for path in RECIPE})
    if seed.MARKER in manifests:
        files[seed.MARKER] = manifests[seed.MARKER]
        files.update(project_recipe())
    if with_tunnel:
        files = tunnel_files(files)
    base = cloud.call("https://compute.googleapis.com/compute/v1/" + IMAGES["cpu"])
    return f"{family}-{digest(base, files)}", base, files


def digest(base, files):
    """Derive a short image identifier from the base image and recipe archive."""
    return hashlib.sha256(base["id"].encode() + payload(files)).hexdigest()[:16]


def runtime_key(base, files):
    """Identify images whose base, interpreter and build recipe match."""
    return digest(
        base,
        {
            k: v
            for k, v in files.items()
            if k == ".python-version" or k not in MANIFESTS
        },
    )


def inventory(cloud):
    """Read all managed images in the active project, newest first."""
    params = {
        "fields": "nextPageToken,items(id,name,family,labels,status,architecture,deprecated,creationTimestamp,diskSizeGb,selfLink)"
    }
    images = []
    while True:
        page = cloud.call("/global/images?" + urlencode(params))
        images.extend(i for i in page.get("items", []) if managed(i))
        if not page.get("nextPageToken"):
            return sorted(images, key=lambda i: i["creationTimestamp"], reverse=True)
        params["pageToken"] = page["nextPageToken"]


def history(repo, revision):
    """Read up to 32 committed manifest changes, ignoring working tree edits."""

    def git(*args):
        return subprocess.check_output(
            ["git", "-C", repo, *args], stderr=subprocess.DEVNULL
        )

    if (
        not isinstance(repo, Path)
        or not repo.is_dir()
        or not re.fullmatch(r"[0-9a-f]{40}", revision)
    ):
        return
    try:
        commits = git("log", "-32", "--format=%H", revision, "--", *MANIFESTS)
        for commit in commits.decode().splitlines():
            try:
                yield {key: git("show", f"{commit}:{key}") for key in MANIFESTS}
            except subprocess.CalledProcessError:
                continue
    except subprocess.CalledProcessError:
        return


def _prior_base_image(cloud, candidates, base, files, family):
    """Permit one week of base drift only for an otherwise identical verified image."""
    now = datetime.now(UTC)
    recent = {}
    for image in candidates.values():
        try:
            age = now - datetime.fromisoformat(image["creationTimestamp"])
        except (TypeError, ValueError, KeyError):
            continue
        if timedelta() <= age < timedelta(days=7) and image["labels"].get("runtime"):
            recent[image["name"]] = image
    if not recent:
        return None

    # Check the public family only on a miss. Recompute both digests so existing
    # images need neither new metadata nor a rebuild to qualify.
    path, ubuntu = IMAGES["cpu"].split("/family/")
    query = urlencode(
        {
            "filter": f'family = "{ubuntu}"',
            "fields": "items(id,creationTimestamp,deprecated/state)",
            "maxResults": 500,
        }
    )
    try:
        catalog = cloud.call(
            "https://compute.googleapis.com/compute/v1/" + path + "?" + query
        )
    except (ApiError, OSError):
        return None
    runtimes = {image["labels"]["runtime"] for image in recent.values()}
    for old in sorted(
        catalog.get("items", []),
        key=lambda item: item["creationTimestamp"],
        reverse=True,
    ):
        if old["id"] == base["id"] or old.get("deprecated", {}).get("state") in {
            "OBSOLETE",
            "DELETED",
        }:
            continue
        runtime = runtime_key(old, files)
        if runtime in runtimes:
            name = f"{family}-{digest(old, files)}"
            if name in recent and recent[name]["labels"]["runtime"] == runtime:
                return recent[name]
    return None


def resolve(
    cloud, slug, manifests, revision, repo=None, choice="auto", *, with_tunnel=False
):
    """Return the best verified image, its expected name, seed inputs and reason."""
    name, base, files = image_spec(cloud, slug, manifests)
    family = _family(slug)
    candidates = {
        i["name"]: i
        for i in inventory(cloud)
        if _selectable(i, family, with_tunnel or seed.MARKER in manifests)
        and choice in ("auto", slug, i["name"])
    }
    variants = [(name, files)]
    if with_tunnel or seed.MARKER in manifests:
        cached = tunnel_files(files)
        variant = (f"{family}-{digest(base, cached)}", cached)
        if with_tunnel:
            variants.insert(0, variant)
        else:
            variants.append(variant)
    if with_tunnel and choice == "auto":
        variants = variants[:1]
        name, files = variants[0]
    if not candidates:
        return None, name, None, f"No verified CPU image available for {slug}."
    for expected, _ in variants:
        if expected in candidates:
            return (
                candidates[expected],
                expected,
                manifests,
                "Runtime and dependency files match.",
            )
    # A verified project image is a package/build cache, not a source checkout.
    # A changed pin or lock must not trigger a full rebuild: the worker verifies
    # its current checkout, attempts an offline sync and fills only cache misses.
    if seed.MARKER in manifests and choice == "auto":
        now = datetime.now(UTC)
        for candidate in candidates.values():
            try:
                age = now - datetime.fromisoformat(candidate["creationTimestamp"])
            except (KeyError, TypeError, ValueError):
                continue
            if (
                timedelta() <= age < timedelta(days=7)
                and candidate["labels"].get("environment-cache") == "yes"
                and candidate["labels"].get("offline-tools") == "v1"
                and (not with_tunnel or candidate["labels"].get("tunnel") == "yes")
            ):
                return (
                    candidate,
                    name,
                    None,
                    "Reuse verified environment cache; independently verify current Python and Lean inputs and fill cache misses.",
                )
    runtimes = {runtime_key(base, inputs): inputs for _, inputs in variants}
    compatible = "Ubuntu, Python and build recipe match. Launch syncs the current lock and fetches missing packages."
    for image in candidates.values():
        if inputs := runtimes.get(image["labels"].get("runtime")):
            commit = image["labels"].get("revision", "")
            if re.fullmatch("[0-9a-f]{40}", commit):
                old = next(history(repo, commit), None)
                if (
                    old
                    and image["name"] == f"{family}-{digest(base, {**inputs, **old})}"
                ):
                    return image, name, old, compatible
            return image, name, None, compatible
    if choice == "auto" and (
        image := _prior_base_image(cloud, candidates, base, files, family)
    ):
        return (
            image,
            name,
            manifests,
            (
                "Only the Ubuntu base changed. Reusing a verified image less than 7 days old. "
                "Use vp image build to refresh now."
            ),
        )
    # Older images lack runtime labels. Reproduce the original full digest
    # with the current base and recipe before trusting any historical cache.
    legacy = {k: i for k, i in candidates.items() if "runtime" not in i["labels"]}
    if legacy:
        for old in history(repo, revision):
            if old[".python-version"] == manifests[".python-version"]:
                key = digest(base, {**files, **old})
                if image := legacy.get(f"{family}-{key}"):
                    return image, name, old, compatible
        return (
            None,
            name,
            None,
            "No older CPU image matched the available Git history and build recipe.",
        )
    return (
        None,
        name,
        None,
        "Verified images differ in Ubuntu base, Python or build recipe.",
    )


def changes(old, new):
    """Summarize changed versions and sources without printing dependency URLs."""

    def packages(files):
        result = {}
        for pkg in tomllib.loads(files["uv.lock"].decode()).get("package", []):
            result.setdefault(pkg["name"], set()).add(
                (pkg.get("version", ""), json.dumps(pkg.get("source"), sort_keys=True))
            )
        return result

    def versions(entries):
        return ", ".join(sorted({v or "local" for v, _ in entries})) or "absent"

    before, after = packages(old), packages(new)
    lines = []
    for key in sorted(before.keys() | after.keys()):
        a, b = before.get(key, set()), after.get(key, set())
        if a != b:
            delta = (
                f"{versions(a)} → {versions(b)}"
                if versions(a) != versions(b)
                else "source changed"
            )
            lines.append(f"{key}  {delta}")
    return lines


def selection(
    cloud, slug, files, revision, repo=None, choice="auto", *, with_tunnel=False
):
    """Report the selected boot image and pin the requested checkout on fallback."""
    image, expected, old, reason = resolve(
        cloud, slug, files, revision, repo, choice, with_tunnel=with_tunnel
    )
    details = {
        "project": slug,
        "revision": revision,
        "expected": expected,
        "link": image["selfLink"] if image else None,
        "reason": reason,
    }
    if not image:
        return dict(details, image="Ubuntu 24.04", match="fallback")
    if seed.MARKER in files:
        details.update(
            image_id=image.get("id"),
            image_disk_gib=int(image.get("diskSizeGb", 50)),
            cache_capable=image["labels"].get("environment-cache") == "yes",
        )
    if image["name"] == expected:
        return dict(details, image=expected, match="exact")

    return dict(
        details,
        image=image["name"],
        match="compatible",
        changes=changes(old, files) if old else None,
    )


def build(
    cloud,
    slug,
    manifests,
    revision,
    region,
    *,
    preview=False,
    with_tunnel=False,
    nat=None,
    verbose=False,
    source=None,
    expected=None,
):
    """Create or reuse a CPU image and mark it verified after a clean offline boot."""
    progress.stage("Checking for a matching CPU image")
    name, base, files = image_spec(cloud, slug, manifests, with_tunnel=with_tunnel)
    if expected is not None and name != expected:
        raise RuntimeError(
            "Image inputs changed before refresh; retry at the next launch"
        )
    family = _family(slug)
    path = "/global/images/" + name
    image = cloud.call(path, missing=True)
    archives = None
    if (
        seed.MARKER in files
        and not preview
        and (image is None or image.get("labels", {}).get("verified") != "yes")
    ):
        from . import buckets, source_cache, worker

        if source is None:
            raise ValueError(
                "Project image build requires the selected committed source"
            )
        launch = {"branch": source.branch, "revision": source.revision}
        # Share one generation across the builder, verifier and private workers.
        bucket = buckets.select(cloud, source.bucket)
        if bucket == buckets.default(cloud):
            buckets.ensure(cloud, bucket)
        descriptor = source_cache.stage(cloud, source, bucket)
        archives = {"source.json": json.dumps(descriptor).encode()}
        archives["build-source.json"] = json.dumps(launch).encode()
        if sibling := worker.adjacent_viper(source):
            with tempfile.TemporaryDirectory() as tmp:
                archives["viper.bundle"] = worker.bundle_viper(
                    Path(tmp), *sibling
                ).read_bytes()
    if image is None:
        if preview:
            print(f"Build and verify {name}")
            return
        create(
            cloud,
            region,
            base,
            files,
            name,
            family,
            nat=nat,
            verbose=verbose,
            archives=archives,
        )
        image = cloud.call(path)
    if not matches(image, family) or image.get("name") != name:
        raise RuntimeError(f"Unexpected image {name}")
    labels = image["labels"]
    verified = labels.get("verified") == "yes"
    # The exact digest proves the inputs for verified images that predate
    # compatibility labels. Preserve valid provenance on a no-op rebuild.
    runtime = runtime_key(base, files)
    complete = (
        labels.get("runtime") == runtime
        and re.fullmatch("[0-9a-f]{40}", labels.get("revision", ""))
        and (
            seed.MARKER not in files
            or labels.get("environment-cache") == "yes"
            and labels.get("offline-tools") == "v1"
        )
    )
    if preview:
        action = "Verify"
        if verified:
            action = "Reuse" if complete else "Refresh metadata for"
        print(f"{action} {name}")
        return
    if not verified:
        with machine(cloud, region, image=image["selfLink"], nat=nat) as host:
            run_remote(
                host, files, "check_image.sh", verbose=verbose, archives=archives
            )
    if not verified or not complete:
        operation(
            cloud,
            path + "/setLabels",
            {
                "labels": {
                    **labels,
                    "verified": "yes",
                    **({"tunnel": "yes"} if with_tunnel else {}),
                    **(
                        {"environment-cache": "yes", "offline-tools": "v1"}
                        if seed.MARKER in files
                        else {}
                    ),
                    "runtime": runtime,
                    "revision": revision,
                },
                "labelFingerprint": image["labelFingerprint"],
            },
        )
    print(f"Verified CPU image {name}", flush=True)
