"""Summarize the pinned checkout and the environment installed on the worker."""

import json
import re
import shlex
import shutil
import socket
import subprocess
import sys
import tomllib
from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, wait
from pathlib import Path
from threading import Lock
from time import monotonic
from urllib.parse import urlencode


def gpu_worker():
    """Identify the worker role from the hostname verified by the launcher."""
    return re.fullmatch(
        r"vp-gpu-[0-9]+-[0-9]+", socket.gethostname().split(".", 1)[0]
    ) is not None


def _manifest(repo, revision, name):
    result = subprocess.run(
        ["git", "--no-replace-objects", "show", f"{revision}:{name}"],
        cwd=repo,
        capture_output=True,
        check=False,
    )
    if result.returncode:
        return {}
    try:
        return tomllib.loads(result.stdout.decode())
    except ValueError:
        return {}


CACHE_PREFIX = "vp-runtime-"


def valid_bucket_name(name):
    """Accept the single-component GCS bucket names used in VIPER destinations."""
    return (
        isinstance(name, str)
        and not re.fullmatch(CACHE_PREFIX + r"[0-9a-f]{40}", name)
        and bool(re.fullmatch(r"[a-z0-9][a-z0-9_-]{1,61}[a-z0-9]", name))
    )


def viper_settings(data):
    """Validate VIPER's optional cloud destination for setup, receipts and recovery."""
    storage = data.get("storage", {})
    remote = data.get("viper_cloud", {})
    if not isinstance(storage, dict) or not isinstance(remote, dict):
        raise TypeError("Expected storage and viper_cloud tables")
    destination = storage.get("destination", "local")
    if not isinstance(destination, str) or (
        destination != "local"
        and not re.fullmatch(r"viper://[a-z][a-z0-9_-]*/[a-z][a-z0-9_-]*", destination)
    ):
        raise ValueError("Invalid storage.destination")
    if "viper_cloud" not in data and destination == "local":
        return None, "", destination
    name = remote.get("bucket")
    if remote.get("provider") != "gcs" or not valid_bucket_name(name):
        raise ValueError("Expected a GCS provider and bucket in viper_cloud")
    prefix = remote.get("prefix", "viper")
    if (
        not isinstance(prefix, str)
        or any(part in ("", ".", "..") for part in prefix.split("/"))
        or "\\" in prefix
        or not prefix.isprintable()
    ):
        raise ValueError("Invalid viper_cloud.prefix")
    # VIPER canonicalizes both logical IDs before constructing its storage target.
    return name, prefix, destination.replace("-", "_")


def viper_bucket(repo, revision):
    """Use the same committed destination for the launch receipt and recovery."""
    try:
        return viper_settings(_manifest(repo, revision, "viper.toml"))[0]
    except (TypeError, ValueError):
        return None


def libraries(project, installed):
    """Match direct requirements to installed distributions without printing URLs."""

    def normalized(name):
        return re.sub(r"[-_.]+", "-", name).lower()

    dependencies = project.get("dependencies") if isinstance(project, dict) else None
    if not isinstance(dependencies, list):
        return []
    versions = {normalized(name): version for name, version in installed if name}
    result = {}
    for req in dependencies:
        if not isinstance(req, str):
            continue
        match = re.match(r"\s*([A-Za-z0-9][A-Za-z0-9_.-]*)", req)
        if match and (version := versions.get(normalized(match[1]))):
            result[normalized(match[1])] = f"{match[1]} {version}"
    return list(result.values())


# Use the project's interpreter to read installed metadata without importing
# project code. The worker's system Python handles TOML even for older projects.
_METADATA = """
import importlib.metadata as metadata
import json
import platform
packages = [d.metadata for d in metadata.distributions()]
print(json.dumps([platform.python_version(), [(p["Name"], p["Version"]) for p in packages]]))
"""


def report(repo, revision, *, python):
    """Print the launch destination and optional versions from the project interpreter."""
    marker = Path(__file__).resolve().parents[1] / "launch-bucket"
    bucket = (
        marker.read_text().strip() if marker.is_file() else viper_bucket(repo, revision)
    )
    if bucket:
        print(f"VIPER bucket · gs://{bucket}")
    if not python:
        return
    interpreter = repo / ".venv/bin/python"
    if not interpreter.is_file():
        print("Environment ready")
        return
    data = subprocess.check_output([interpreter, "-IB", "-c", _METADATA], cwd=repo)
    # A site startup hook can write its own line before the metadata.
    try:
        version, installed = json.loads(data.splitlines()[-1])
    except (IndexError, ValueError):
        print("Environment ready · Package details unavailable")
        return
    unit = "package" if len(installed) == 1 else "packages"
    print(f"Environment ready · {len(installed)} {unit} · Python {version}")
    # Sync consumes restored edits too. Only the VIPER destination stays pinned.
    manifest = repo / "pyproject.toml"
    if manifest.is_symlink() or not manifest.is_file():
        return
    try:
        with manifest.open("rb") as stream:
            project = tomllib.load(stream).get("project")
    except (OSError, ValueError):
        return
    if names := libraries(project, installed):
        print("Libraries · " + " · ".join(names))


def rewrite_bucket(data, original, target):
    """Change only a matching GCS bucket and validate the resulting TOML."""
    if not valid_bucket_name(original) or not valid_bucket_name(target):
        raise ValueError("Invalid recovery bucket")
    text = data.decode()
    if original == target or original not in text:
        return data
    settings = tomllib.loads(text)
    if viper_settings(settings)[0] != original:
        return data
    updated = re.sub(
        r"""(?m)^([ \t]*bucket[ \t]*=[ \t]*["'])"""
        + re.escape(original)
        + r"""(?=["'])""",
        lambda m: m[1] + target,
        text,
    )
    settings["viper_cloud"]["bucket"] = target
    if tomllib.loads(updated) != settings:
        raise ValueError("Cannot safely override the VIPER bucket")
    return updated.encode()


def bind_bucket(repo, target):
    """Keep the selected bucket on the VM and the repository value in Git."""
    path = repo / "viper.toml"
    if path.is_symlink():
        raise ValueError("Expected a regular viper.toml")
    if not path.is_file():
        return
    data = path.read_bytes()
    original = viper_settings(tomllib.loads(data.decode()))[0]
    if not original or original == target:
        return
    updated = rewrite_bucket(data, original, target)
    for mode, before, after in (
        ("clean", target, original),
        ("smudge", original, target),
    ):
        cmd = shlex.join(
            ["python3", "-IB", str(Path(__file__).resolve()), "--filter", before, after]
        )
        subprocess.run(
            ["git", "config", "--local", "filter.vp." + mode, cmd],
            cwd=repo,
            check=True,
        )
    subprocess.run(
        ["git", "config", "--local", "filter.vp.required", "true"],
        cwd=repo,
        check=True,
    )
    with (repo / ".git/info/attributes").open("a") as stream:
        stream.write("\n/viper.toml filter=vp\n")
    path.write_bytes(updated)


def artifact_command(repo, revision, bucket):
    """Resolve the fetch before changing a local checkout."""
    configured, prefix, destination = viper_settings(
        _manifest(repo, revision, "viper.toml")
    )
    if not configured or destination == "local":
        return
    if not valid_bucket_name(bucket):
        raise ValueError("Missing VIPER recovery bucket")
    python = repo / ".venv/bin/python"
    if not python.is_file():
        raise RuntimeError("VIPER recovery requires the project's .venv/bin/python")
    owner, workspace = destination.removeprefix("viper://").split("/")
    return [
        python,
        "-IBu",
        str(Path(__file__).resolve()),
        "--import-copies",
        bucket,
        prefix,
        owner,
        workspace,
    ]


GIB = 1024**3
RESTORE_WORKERS = 4
# Large content-addressed blobs are restored by a single snapshot at a time.
# Small shared metadata remains parallel so it cannot serialize the entire workspace.
RESTORE_LARGE_BYTES = 64 * 1024**2
RESTORE_RANGE_WORKERS = 16
DISK_RESERVE = 5 * GIB


def payload_sizes(cloud, bucket, directory):
    """List immutable content-addressed object sizes without downloading payloads."""
    if not valid_bucket_name(bucket):
        raise ValueError("Missing VIPER recovery bucket")
    params = {"prefix": directory, "fields": "nextPageToken,items(name,size)"}
    sizes, tokens = {}, set()
    while True:
        page = cloud.call(
            f"https://storage.googleapis.com/storage/v1/b/{bucket}/o?{urlencode(params)}"
        )
        for item in page.get("items", []):
            name = item["name"]
            if not name.startswith(directory):
                raise ValueError("VIPER inventory escaped its workspace")
            digest = name.removeprefix(directory)
            if not re.fullmatch(r"[0-9a-f]{64}", digest):
                continue
            size = int(item["size"])
            if size < 0 or (digest in sizes and sizes[digest] != size):
                raise ValueError("Inconsistent VIPER object inventory")
            sizes[digest] = size
        token = page.get("nextPageToken")
        if not token:
            return sizes
        if token in tokens:
            raise ValueError("Repeated VIPER inventory page")
        tokens.add(token)
        params["pageToken"] = token


def workspace_disk_gib(cloud, bucket, prefix, destination, base, *, hydrate, inputs):
    """Keep the normal system disk allowance plus data and concurrent staging space."""
    workspace = f"{prefix}/{destination.removeprefix('viper://')}"
    blobs = payload_sizes(cloud, bucket, workspace + "/blobs/")
    # The lazy worker can still cache artifacts during later verification.
    total = sum(blobs.values())
    # Distinct snapshots may independently authenticate identical large bytes.
    # Each restore worker can temporarily stage one full file beside the cache.
    staging = (RESTORE_WORKERS if hydrate else 1) * max(blobs.values(), default=0)
    if inputs:
        input_sizes = payload_sizes(cloud, bucket, workspace + "/inputs/")
        for digest in inputs.values():
            if digest in input_sizes:
                total += input_sizes[digest]
            elif digest in blobs:
                total += blobs[digest]
            else:
                raise ValueError(f"Missing pinned VIPER input {digest}")
    return ((base + (total + staging + DISK_RESERVE + GIB - 1) // GIB + 9) // 10) * 10


def require_disk_space(path, needed):
    """Check the actual destination filesystem, reserving space for metadata and OS."""
    while not path.exists():
        path = path.parent
    free = shutil.disk_usage(path).free
    if free < needed + DISK_RESERVE:
        raise RuntimeError(
            f"Insufficient disk space at {path}: {free / GIB:.2f} GiB free, "
            f"{(needed + DISK_RESERVE) / GIB:.2f} GiB required including reserve. "
            "Increase the boot disk capacity before restoring VIPER."
        )


def snapshot_disk_budget(copies, objects):
    """Budget unique missing cache bytes plus one staging file per restore worker."""
    sizes = {}
    for copy in copies:
        for member in copy.source_files:
            if member.sha256 in sizes and sizes[member.sha256] != member.bytes:
                raise ValueError("Conflicting VIPER file sizes for the same digest")
            sizes[member.sha256] = member.bytes
    missing = 0
    for digest, size in sizes.items():
        path = objects / digest[:2] / digest
        if not path.is_file() or path.is_symlink() or path.stat().st_size != size:
            missing += size
    return missing + RESTORE_WORKERS * max(sizes.values(), default=0)


def fetch_artifacts(repo, command):
    """Run VIPER after Git replay and keep local JSON output clean."""
    if not command:
        return
    if gpu_worker():
        print("VIPER · GPU artifacts recover on demand", flush=True)
        return
    result = subprocess.run(command, cwd=repo, stdout=sys.stderr, check=False)
    if result.returncode:
        raise RuntimeError("Git restored, but VIPER artifact recovery failed")
    print("VP_STAGE Synchronizing VIPER artifact catalog", flush=True)
    catalog = subprocess.run(
        [command[0], "-IBu", "-m", "viper.cli", "catalog", "sync"],
        cwd=repo,
        stdout=sys.stderr,
        check=False,
    )
    if catalog.returncode:
        # Recovery is durable even when a historical record prevents indexing.
        print("Warning: VIPER catalog sync incomplete; retry viper catalog sync", file=sys.stderr, flush=True)


def schedule_catalog(repo, python):
    """Start verified indexing outside the worker readiness path."""
    if gpu_worker():
        return
    directory = repo / ".viper"
    directory.mkdir(parents=True, exist_ok=True)
    log = directory / "catalog-sync.log"
    with log.open("ab") as output:
        subprocess.Popen(
            [python, "-IBu", "-m", "viper.cli", "catalog", "sync"],
            cwd=repo,
            stdin=subprocess.DEVNULL,
            stdout=output,
            stderr=subprocess.STDOUT,
            start_new_session=True,
        )
    print("VIPER · artifacts recover on demand; catalog indexing in background", flush=True)
    print("  Log: .viper/catalog-sync.log", flush=True)



def restore_snapshots(copies, restore_one, completed):
    """Bound parallel restores without racing downloads of the same large blob.

    The first successful import initializes VIPER's registry. Every subsequent
    import still performs its own manifest and committed-version checks in VIPER.
    """
    if not copies:
        return
    jobs = [
        (
            item,
            frozenset(
                member.sha256
                for member in item[1].source_files
                if member.bytes >= RESTORE_LARGE_BYTES
            ),
            sum(member.bytes for member in item[1].source_files),
        )
        for item in copies
    ]
    # Initialize on a small snapshot rather than blocking all workers behind a
    # large artifact. Then start the largest mutually independent payloads first.
    initial = min(range(len(jobs)), key=lambda i: jobs[i][2])
    completed(restore_one(jobs.pop(initial)[0]))
    jobs.sort(key=lambda j: -j[2])
    active = {}
    with ThreadPoolExecutor(max_workers=RESTORE_WORKERS) as pool:
        try:
            while jobs or active:
                occupied = set().union(*active.values())
                while len(active) < RESTORE_WORKERS:
                    index = next(
                        (
                            i
                            for i, (_, keys, _) in enumerate(jobs)
                            if keys.isdisjoint(occupied)
                        ),
                        None,
                    )
                    if index is None:
                        break
                    item, keys, _ = jobs.pop(index)
                    active[pool.submit(restore_one, item)] = keys
                    occupied.update(keys)
                done, _ = wait(active, return_when=FIRST_COMPLETED)
                for task in done:
                    del active[task]
                    completed(task.result())
        finally:
            for task in active:
                task.cancel()


class RestoreTransfers:
    """Bound VIPER's sliced GCS downloads and report completed physical bytes."""

    def __init__(self):
        self.lock = Lock()
        self.bytes = self.count = self.unique_bytes = 0
        self.seen = set()
        self.last_message = monotonic()

    def configure(self, cloud):
        # The dedicated GCS transfer preset disables slicing altogether; use
        # the provider's independent range-worker setting instead.
        provider = cloud.provider
        per_snapshot = max(1, RESTORE_RANGE_WORKERS // RESTORE_WORKERS)
        if hasattr(provider, "sliced_fetch_max_workers"):
            provider.sliced_fetch_max_workers = min(
                provider.sliced_fetch_max_workers, per_snapshot
            )
        if hasattr(provider, "max_workers"):
            provider.max_workers = min(provider.max_workers, per_snapshot)
        if hasattr(provider, "progress"):
            provider.progress = self.progress

    def progress(self, event):
        if event.phase not in ("stream_fetch_start", "stream_fetch_done", "fetch_done"):
            return
        size = event.bytes or 0
        with self.lock:
            if event.phase == "stream_fetch_start":
                if size >= RESTORE_LARGE_BYTES:
                    print(
                        f"VP_STAGE Fetching VIPER payload · {size / 1e9:.2f} GB · "
                        f"{self.bytes / 1e9:.2f} GB transferred",
                        flush=True,
                    )
                return
            self.count += 1
            self.bytes += size
            key = event.bucket, event.key
            if key not in self.seen:
                self.seen.add(key)
                self.unique_bytes += size
            if size >= RESTORE_LARGE_BYTES or monotonic() - self.last_message >= 5:
                print(
                    f"VP_STAGE Downloaded VIPER · {self.count} objects · "
                    f"{self.bytes / 1e9:.2f} GB transferred",
                    flush=True,
                )
                self.last_message = monotonic()

    def report(self):
        print(
            f"VIPER · {self.count} payload downloads · {len(self.seen)} distinct objects · "
            f"{self.bytes / 1e9:.2f} GB transferred "
            f"({self.unique_bytes / 1e9:.2f} GB distinct)",
            flush=True,
        )


def restore_ontology(root, target, copies):
    """Merge standalone ontology records with the project's pinned VIPER API."""
    from viper.storage import ArtifactStore

    store = ArtifactStore(root, targets=(target,))
    restore = getattr(store, "restore_ontology", None)
    if not callable(restore) or not hasattr(store, "discover_ontology_copies"):
        print("VIPER · upgrade pin for exact standalone ontology recovery", flush=True)
        return
    print("VP_STAGE Restoring VIPER ontology", flush=True)
    count = restore(copies=tuple(copies))
    print(f"VIPER · {count} ontology records restored", flush=True)


def import_copies(bucket, prefix, owner, workspace, *, ontology_only=False):
    """Import verified copies through the project's installed VIPER."""
    if gpu_worker() and not ontology_only:
        print("VIPER · GPU artifacts recover on demand", flush=True)
        return

    from viper.cloud import (
        GcsRepository,
        PublicationTarget,
        SnapshotCopy,
        ViperCloud,
        ViperCloudDestination,
    )
    from viper.serialization import document_digest
    from viper.storage import ArtifactStore, import_publication_copies

    if ontology_only and not hasattr(ArtifactStore, "discover_ontology_copies"):
        print("VIPER · upgrade pin for exact standalone ontology recovery", flush=True)
        return

    root = Path.cwd()
    destination = ViperCloudDestination(owner=owner, workspace=workspace)
    target = PublicationTarget(
        repository=GcsRepository(bucket=bucket, prefix=prefix), destination=destination
    )
    cloud = ViperCloud.for_target(root, target)
    pointers = {
        path.stem: path
        for path in (root / ".viper/pointers/versions").glob("*.sha256")
        if re.fullmatch("[0-9a-f]{64}", path.stem) and path.resolve() == path
    }
    config = (
        _manifest(root, "HEAD", "pyproject.toml").get("tool", {}).get("vp", {})
    )
    hydrate = ontology_only or config.get("hydrate") is True
    required = set()
    manifest = root / ".viper/pointers/required.sha256"
    if hydrate and not ontology_only and manifest.is_file():
        required = set(manifest.read_text().splitlines())
        if not required or required - pointers.keys():
            raise ValueError("Missing or invalid required VIPER version pins")

    def check_pointer(digest, copy):
        pointer = pointers.get(digest)
        if pointer and not cloud.matches_copy_version(
            copy, pointer.read_text().strip()
        ):
            raise ValueError(f"VIPER snapshot differs from restored pointer {digest}")
        return digest, copy

    if ontology_only:
        # Only the dedicated, authenticated pack index. Hydrate those copies
        # once using the same disk budget, transport and generation verification.
        print("VP_STAGE Listing VIPER ontology packs", flush=True)
        store = ArtifactStore(root, targets=(target,))
        copies = [
            check_pointer(document_digest(copy), copy)
            for copy in store.discover_ontology_copies()
        ]
    else:
        print("VP_STAGE Listing VIPER snapshots", flush=True)
        keys = [
            key
            for key in cloud.provider.iter_discovery(destination, "snapshots")
            if re.fullmatch(r"snapshots/[0-9a-f]{64}/copies/[0-9a-f]{64}\.json", key)
        ]

        def read_copy(key):
            # Bind all metadata before downloading any file.
            raw = cloud.provider.read_discovery(destination, key)
            if raw is None:
                raise RuntimeError("VIPER snapshot record disappeared during recovery")
            copy = SnapshotCopy.model_validate_json(raw)
            digest = document_digest(copy)
            if key != f"snapshots/{document_digest(copy.source)}/copies/{digest}.json":
                raise ValueError("VIPER snapshot record failed digest verification")
            return check_pointer(digest, copy)

        with ThreadPoolExecutor(max_workers=RESTORE_WORKERS) as pool:
            copies = list(pool.map(read_copy, keys))
        if hydrate and (not copies or required - {digest for digest, _ in copies}):
            raise RuntimeError("Incomplete VIPER workspace: required snapshots missing")
    objects = root / ".viper/store/objects"
    budget = snapshot_disk_budget((copy for _, copy in copies), objects)
    if copies:
        require_disk_space(objects, budget)
        print(
            f"VIPER · disk preflight: {budget / GIB:.2f} GiB transfer budget",
            flush=True,
        )

    transfers = RestoreTransfers()

    def restore_one(item):
        # VIPER owns snapshot locks, digest checks and registry transactions.
        digest, copy = item
        import_publication_copies(
            [copy],
            root=root,
            targets=(target,),
            hydrate=hydrate,
            check_space=lambda needed: require_disk_space(objects, needed),
            prepare_cloud=transfers.configure,
        )
        return digest, sum(member.bytes for member in copy.source_files)

    count = verified = 0

    def completed(result):
        nonlocal count, verified
        digest, size = result
        pointers.pop(digest, None)
        count += 1
        verified += size
        unit, divisor = ("GB", 1e9) if verified >= 1e9 else ("MB", 1e6)
        print(
            f"VP_STAGE Restoring VIPER · {count}/{len(copies)} snapshots · {verified / divisor:.2f} {unit} verified",
            flush=True,
        )

    print(f"VP_STAGE Restoring VIPER · 0/{len(copies)} snapshots", flush=True)
    restore_snapshots(copies, restore_one, completed)
    if hydrate and not ontology_only and (not count or required.intersection(pointers)):
        missing = sorted(required.intersection(pointers))
        raise RuntimeError(
            f"Incomplete VIPER workspace, fetched {count}, missing {missing}"
        )
    print(f"VIPER · {count} snapshots restored")
    # The complete copy import above has authenticated and cached the ontology
    # payload/index members. VIPER merges them through those same verified paths.
    restore_ontology(root, target, (copy for _, copy in copies))
    transfers.report()
    if pointers and not required and not ontology_only:
        print(f"Warning: {len(pointers)} VIPER pointers unavailable in this workspace")


if __name__ == "__main__":
    if sys.argv[1:2] == ["--restore-ontology"]:
        import_copies(*sys.argv[2:], ontology_only=True)
        sys.exit(0)
    if sys.argv[1:2] == ["--import-copies"]:
        import_copies(*sys.argv[2:])
        sys.exit(0)
    if sys.argv[1:2] == ["--fetch"]:
        fetch_artifacts(Path.cwd(), artifact_command(Path.cwd(), *sys.argv[2:]))
        sys.exit(0)
    if sys.argv[1:2] == ["--filter"]:
        sys.stdout.buffer.write(rewrite_bucket(sys.stdin.buffer.read(), *sys.argv[2:]))
        sys.exit(0)
    if sys.argv[1:2] == ["--bind"]:
        bind_bucket(Path.cwd(), sys.argv[2])
        sys.exit(0)
    marker = Path(__file__).resolve().parents[1] / "launch-revision"
    revision = marker.read_text().strip() if marker.is_file() else "HEAD"
    report(Path.cwd(), revision, python="--python" in sys.argv)
