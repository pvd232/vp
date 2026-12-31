"""Fill one runtime layer. Only a generation-checked directory entry makes it visible."""

import base64
import json
import re
import time
import uuid
from concurrent.futures import Future, ThreadPoolExecutor
from dataclasses import replace

from . import cache_storage, git_access, progress, runtime, runtime_inputs
from .cache_build import Builds
from .cache_objects import Conflict, Objects
from .cache_recipe import recipe
from .cache_retention import Registry, _inspect_target
from .cloud import ApiError

LEASE_SECONDS = 180
REQUIRED = {"tools", "source", "python"}
LAYERS = REQUIRED | {"lean/project-lake", "lean/viper-lake"}


def publish(current, live, verified, pinned, digest):
    """An absent pin permits the first digest. An existing one never changes."""
    return current and live and verified and (pinned is None or pinned == digest)


def _remote(source):
    slug = git_access._github_slug(source.origin)
    if not slug or not re.fullmatch("[0-9a-f]{40}", source.revision):
        raise ValueError("Expected a pinned GitHub project")
    # An advertised tip is sufficient even without a GitHub API login.
    ref = "refs/heads/" + source.branch
    tip, _ = git_access._probe(
        None, "git", "ls-remote", "--", source.origin, "HEAD", ref
    )
    if any(
        f"{source.revision}\t{name}" in (tip or "").splitlines()
        for name in ("HEAD", ref)
    ):
        return
    # Replays may pin a reachable commit older than the advertised tip.
    sha, _ = git_access._probe(
        None,
        "gh",
        "api",
        "--hostname",
        "github.com",
        f"repos/{slug}/git/commits/{source.revision}",
        "--jq",
        ".sha",
    )
    if sha != source.revision:
        raise ValueError(
            "Cannot verify the project commit on GitHub. Push it or check access."
        )


def _check_object(info, receipt):
    if (
        not info
        or not info.get("crc32c")
        or info["generation"] != receipt["generation"]
        or str(info["size"]) != str(receipt["size"])
        or type(receipt["size"]) is not int
        or receipt["size"] <= 0
        or not re.fullmatch("[0-9a-f]{64}", receipt["sha256"])
    ):
        raise ValueError("Runtime object differs from its verified receipt")


def _output(build):
    # Only the final trusted upload step can attest to the tested bytes.
    outputs = build["results"]["buildStepOutputs"]
    if len(outputs) != 4 or not outputs[-1]:
        raise ValueError("Missing trusted upload receipt")
    raw = outputs[-1]
    receipt = json.loads(base64.b64decode(raw, validate=True))
    if set(receipt) != {"sha256", "size", "generation"}:
        raise ValueError("Unexpected runtime build output")
    return receipt


class Cache:
    """Use one administrator-selected directory region for every launch in a scope."""

    def __init__(
        self, launcher, publisher, policy, directory_zone, image, *, github_secret=None
    ):
        if (
            publisher.project != launcher.project
            or publisher.account != policy.publisher
        ):
            raise ValueError("Expected the approved regional cache publisher")
        self.launcher = launcher
        self.policy = policy
        self.directory_zone = directory_zone
        self.image = image
        self.github_secret = github_secret
        self.build_seconds = 0.0
        self._verified = None
        self.directory = Objects(launcher)
        self.objects = Objects(publisher)

    def verify_revision(self, source):
        """Check the frozen checkout while placement is being priced."""
        self._verified = None
        _remote(source)
        self._verified = (source.origin, source.branch, source.revision)

    @property
    def registry(self):
        return Registry(self)

    def fill(
        self, source, request, selection, zone, layer, *, pinned=None, timeout=3600
    ):
        plan = runtime.plan(self.launcher, request, source, selection)
        operation = self._prepare(plan, source, zone, layer, pinned)
        if layer != "tools":
            _remote(source)
        with self.registry.reading():
            return operation.run(timeout)

    def lookup(self, source, request, selection, zone, layer, *, pinned=None):
        """Read only. A verified regional miss is distinct from denied access."""
        plan = runtime.plan(self.launcher, request, source, selection)
        operation = self._prepare(plan, source, zone, layer, pinned)
        if layer != "tools":
            _remote(source)
        home = cache_storage.ensure(
            self.launcher, self.policy, self.directory_zone, plan["scope"]
        )
        return operation.lookup() if home else None

    def resolve(
        self, source, request, selection, zone, layers, *, preview, reader=None, plan=None
    ):
        """Read one placement in parallel. Finish all checks before any writes."""
        progress.stage("Checking regional runtime")
        # The CLI already froze these identities before selecting a region.
        # Reusing the plan also keeps a moving image family pinned on retries.
        if plan is None:
            plan = runtime.plan(self.launcher, request, source, selection)
        elif (
            plan["scope"] != runtime.audience(self.launcher, source)
            or plan["revision"] != source.revision
            or plan["kind"] != request.kind
            or plan["image_id"] != selection["image_id"]
            or plan["image"] != request.image
        ):
            raise ValueError("Launch runtime does not match the selected source or image")
        operations = {
            name: self._prepare(plan, source, zone, name, None)
            for name in sorted(layers)
        }
        scope = plan["scope"]
        directory = reader.take(self) if not preview and reader is not None else None
        home = self.policy.bucket(self.directory_zone)
        checked = directory == (scope, home)
        with ThreadPoolExecutor(max_workers=len(LAYERS) + 2) as pool:
            # Consume this launch's preflight once. A retry in another
            # region or a direct cache call must verify the revision again.
            verified, self._verified = self._verified, None
            remote = None
            if operations.keys() - {"tools"} and verified != (
                source.origin, source.branch, source.revision
            ):
                remote = pool.submit(_remote, source)
            # Previews have no registry reader. Start the same read-only target
            # audit alongside the directory check, without registering a lease.
            target = confirmation = None
            if self.policy.bucket(zone) != home:
                if checked:
                    target, confirmation = reader.take_target(self, zone)
                if target is None:
                    target = Future()
                    confirmation = pool.submit(_inspect_target, self, zone, scope, target)
            if not checked:
                home = cache_storage.ensure(
                    self.launcher, self.policy, self.directory_zone, scope
                )
            if target is None:
                target = home
            reads = {
                name: pool.submit(operation.lookup, target)
                for name, operation in operations.items()
                if home
            }
            if remote:
                remote.result()
            # A miss in every directory row would otherwise hide audit errors.
            if isinstance(target, Future):
                bucket = target.result()
                if confirmation and confirmation.result() != bucket:
                    raise ValueError("Runtime bucket changed during verification")
            found = {}
            for name, read in reads.items():
                try:
                    entry = read.result()
                except Conflict:
                    if preview:
                        raise
                    continue
                if entry is not None:
                    found[name] = entry

        if not preview:
            for name, operation in operations.items():
                if name not in found:
                    progress.stage(f"Filling regional {name}")
                    found[name] = operation.run(3600)
        return found

    def _prepare(self, plan, source, zone, layer, pinned):
        """Derive each identity from the same freshly verified project plan."""
        if layer not in LAYERS:
            raise ValueError("Unsupported regional runtime layer")
        item = plan["layers"].get(layer)
        if not item or item["action"] in {"unsupported", "incomplete"}:
            raise ValueError("Cannot fill an incomplete or unsupported runtime")
        if pinned is not None and not re.fullmatch("[0-9a-f]{64}", pinned):
            raise ValueError("Expected a pinned SHA-256 digest")
        # Tool image and recipe revisions are part of the storage format. Keep
        # the logical key in the receipt for comparison with the launch plan.
        identity = {
            "schema": 1,
            "scope": plan["scope"],
            "layer": layer,
            "key": item["key"],
            "image": self.image,
        }
        return _Fill(self, identity, source, zone, pinned)


class _Fill:
    def __init__(self, cache, identity, source, zone, pinned):
        self.cache = cache
        self.identity = identity
        self.key = runtime_inputs.fingerprint(identity)
        self.path = f"control/{self.key}.json"
        self.source = source
        self.zone = zone
        self.pinned = pinned
        self.owner = uuid.uuid4().hex
        self.home = cache.policy.bucket(cache.directory_zone)
        self.target = cache.policy.bucket(zone)

    def _bucket(self, zone, *, create=False):
        name = cache_storage.ensure(
            self.cache.launcher,
            self.cache.policy,
            zone,
            self.identity["scope"],
            create=create,
        )
        if not name:
            raise ValueError("A registered runtime bucket is missing")
        return name

    def lookup(self, target=None):
        row, _ = self._read()
        if self.target not in row["replicas"]:
            return None
        return self._replica(row, self.target, target)

    def _read(self):
        row, version = self.cache.directory.read(self.home, self.path)
        if row is None:
            row = {"identity": self.identity, "replicas": {}, "sha256": None}
        if row["identity"] != self.identity or bool(row["replicas"]) != bool(
            row["sha256"]
        ):
            raise ValueError("Invalid runtime directory entry")
        if self.pinned is not None and row["sha256"] not in (None, self.pinned):
            raise ValueError("Pinned runtime digest differs from the directory")
        if row.get("pin") is not None:
            if self.pinned is not None and self.pinned != row["pin"]:
                raise ValueError("Conflicting runtime pin")
            self.pinned = row["pin"]
        return row, version

    def _replica(self, row, bucket, checked=None):
        zone = row["replicas"][bucket]["zone"]
        if self.cache.policy.bucket(zone) != bucket:
            raise ValueError("Runtime replica outside approved scope")
        if checked is None:
            checked = self._bucket(zone)
        elif isinstance(checked, Future):
            checked = checked.result()
        if checked != bucket:
            raise ValueError("Runtime replica outside approved scope")
        return verified_replica(self.cache, row, bucket)

    def _save(self, row, version):
        if row["owner"] != self.owner or time.time() >= row["expires"]:
            raise Conflict("Lost runtime lease")
        row["expires"] = time.time() + LEASE_SECONDS
        return self.cache.directory.write(self.home, self.path, row, version)

    def run(self, timeout):
        deadline = time.monotonic() + timeout
        self._bucket(self.cache.directory_zone, create=True)
        while time.monotonic() < deadline:
            try:
                row, version = self._read()
            except Conflict:
                continue
            if self.target in row["replicas"]:
                return self._replica(row, self.target)
            if row.get("expires", 0) > time.time() and row.get("owner") != self.owner:
                time.sleep(2)
                continue
            row.update(
                owner=self.owner, expires=time.time() + LEASE_SECONDS, pin=self.pinned
            )
            try:
                version = self._save(row, version)
                if row["replicas"]:
                    origin = self._replica(row, next(iter(row["replicas"])))
                    self._commit(row, version, self.zone, origin)
                else:
                    self._build(row, version, deadline)
            except Conflict:
                # A winning generation, never local state, determines what is visible.
                continue
        raise TimeoutError("Runtime fill pending. Retry to resume the same build.")

    def _build(self, row, version, deadline):
        job = row.get("job")
        if job is None:
            job = {
                "zone": self.zone,
                "token": uuid.uuid4().hex,
                "revision": self.source.revision,
            }
        zone = job["zone"]
        bucket = self._bucket(zone, create="job" not in row)
        name = f"candidate/{job['token']}" + runtime_inputs.archive_suffix(
            self.identity["layer"]
        )
        policy = self.cache.policy
        builds = Builds(
            self.cache.launcher, zone.rsplit("-", 1)[0], builder=policy.builder
        )
        body = recipe(
            replace(self.source, revision=job["revision"]),
            self.identity["layer"],
            bucket,
            name,
            image=self.cache.image,
            github_secret=self.cache.github_secret,
            service_account=f"projects/{policy.project}/serviceAccounts/{policy.builder}",
        )
        started = time.monotonic()
        version = self._submit(row, version, builds, job, body)
        while time.monotonic() < deadline:
            result = builds.get(job["id"], job["token"], expected=body)
            status = result["status"]
            if status == "SUCCESS":
                self.cache.build_seconds += time.monotonic() - started
                receipt = _output(result)
                _check_object(self.cache.objects.stat(bucket, name), receipt)
                origin = dict(receipt, bucket=bucket, object=name, build=job["id"])
                self._commit(row, version, zone, origin)
                return
            if status in {
                "FAILURE",
                "INTERNAL_ERROR",
                "TIMEOUT",
                "CANCELLED",
                "EXPIRED",
            }:
                self._failed(row, version)
                raise RuntimeError(f"Runtime build {job['id']} ended with {status}")
            if status not in {"QUEUED", "PENDING", "WORKING"}:
                raise RuntimeError("Unknown runtime build status")
            if row["expires"] - time.time() < LEASE_SECONDS / 2:
                version = self._save(row, version)
            time.sleep(3)

    def _submit(self, row, version, builds, job, body):
        if "job" not in row:
            # Write intent BEFORE the only POST. A lost response is not a failed build.
            job["recipe"] = runtime_inputs.fingerprint(body)
            row["job"] = job
            version = self._save(row, version)
            try:
                job["id"] = builds.submit(job["token"], body)
            except ApiError as exc:
                if exc.status in {400, 401, 403, 404}:
                    self._failed(row, version)
                raise
        elif job["recipe"] != runtime_inputs.fingerprint(body):
            raise ValueError("Resume the pending build with its original recipe")
        elif not job.get("id"):
            job["id"] = builds.find(job["token"])
            if not job["id"]:
                raise RuntimeError(
                    f"Unresolved submission {job['token']}. Reconcile before retrying."
                )
        return self._save(row, version)

    def _failed(self, row, version):
        if time.time() >= row["expires"]:
            raise Conflict("Lost runtime lease")
        for key in ("job", "expires", "owner"):
            row.pop(key, None)
        self.cache.directory.write(self.home, self.path, row, version)

    def _commit(self, row, version, zone, origin):
        if self.pinned is not None and origin["sha256"] != self.pinned:
            raise ValueError("Rebuilt runtime differs from the pinned digest")
        bucket = self._bucket(zone, create=bool(row["replicas"]))
        version = self._save(row, version)
        prefix = f"committed/{self.key}/{uuid.uuid4().hex}"
        name = prefix + runtime_inputs.archive_suffix(self.identity["layer"])
        objects = self.cache.objects
        info = objects.copy(
            origin["bucket"], origin["object"], origin["generation"], bucket, name
        )
        manifest = {
            "identity": self.identity,
            "bucket": bucket,
            "object": name,
            "generation": info["generation"],
            "crc32c": info["crc32c"],
            "size": origin["size"],
            "sha256": origin["sha256"],
            "build": origin["build"],
        }
        _check_object(info, manifest)
        path = prefix + ".json"
        generation = objects.write(bucket, path, manifest, "0")
        # Publish the immutable manifest reference last. Expired owners may leave
        # orphan objects, but cannot change the directory after a takeover.
        current, latest = self._read()
        if not publish(
            latest == version and current.get("owner") == self.owner,
            time.time() < current.get("expires", 0),
            bool(generation),
            current["sha256"] or self.pinned,
            manifest["sha256"],
        ):
            raise Conflict("Lease or digest changed before publication")
        current["replicas"][bucket] = {
            "zone": zone,
            "manifest": path,
            "generation": generation,
            "fingerprint": runtime_inputs.fingerprint(manifest),
        }
        current["sha256"] = manifest["sha256"]
        current.pop("pin", None)
        for key in ("job", "expires", "owner"):
            current.pop(key, None)
        self.cache.directory.write(self.home, self.path, current, version)


def verified_replica(cache, row, bucket):
    """Check a directory entry after the caller verifies its regional bucket."""
    key = runtime_inputs.fingerprint(row["identity"])
    ref = row["replicas"][bucket]
    if not re.fullmatch(rf"committed/{key}/[0-9a-f]{{32}}[.]json", ref["manifest"]):
        raise ValueError("Unexpected runtime manifest path")
    # Derive the only allowed archive path before reading untrusted metadata.
    archive = ref["manifest"].removesuffix(".json") + runtime_inputs.archive_suffix(
        row["identity"]["layer"]
    )
    with ThreadPoolExecutor(max_workers=1) as pool:
        metadata = pool.submit(cache.objects.stat, bucket, archive)
        manifest, generation = cache.objects.read_pinned(
            bucket, ref["manifest"], ref["generation"]
        )
    if (
        not manifest
        or generation != ref["generation"]
        or manifest["object"] != archive
        or runtime_inputs.fingerprint(manifest) != ref["fingerprint"]
        or manifest["identity"] != row["identity"]
        or manifest["bucket"] != bucket
        or manifest["sha256"] != row["sha256"]
    ):
        raise ValueError("Stale or corrupt runtime manifest")
    info = metadata.result()
    _check_object(info, manifest)
    if info["crc32c"] != manifest["crc32c"]:
        raise ValueError("Runtime checksum changed")
    return manifest
