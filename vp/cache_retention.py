"""Keep verified runtime references and collection intents in one GCS CAS record."""

import json
import math
import re
import time
import uuid
from concurrent.futures import Future, ThreadPoolExecutor
from contextlib import contextmanager

from . import cache_storage, project, runtime_inputs
from .cache_objects import Conflict
from .scripts import cache_install

INDEX = "control/retention.json"
GRACE = 30 * 24 * 3600


def collect(complete, owned, same_generation, protected, retired_at, now):
    return (
        complete
        and owned
        and same_generation
        and not protected
        and retired_at is not None
        and now >= retired_at + GRACE
    )


def _inspect_target(cache, zone, scope, authorized):
    """Allow pinned metadata reads during the final policy comparison only."""
    options = {}
    if cache.policy.managed_folders:
        options["authorized"] = authorized.set_result
    try:
        result = cache_storage.ensure(
            cache.launcher, cache.policy, zone, scope, **options
        )
    except BaseException as exc:
        if not authorized.done():
            authorized.set_exception(exc)
        raise
    if not authorized.done():
        authorized.set_result(result)
    return result


class _Reader:
    """One directory check belongs to one active reader and one placement."""

    def __init__(self, cache, scope, directory, target):
        self.target = target
        self.cache = cache
        self.directory = (scope, directory)

    def take(self, cache):
        if cache is not self.cache:
            raise ValueError("Reader belongs to another runtime cache")
        directory = self.directory
        self.directory = None
        return directory

    def take_target(self, cache, zone):
        if cache is not self.cache:
            raise ValueError("Reader belongs to another runtime cache")
        target, self.target = self.target, None
        if target and target[0] == cache.policy.bucket(zone):
            return target[1], target[2]
        return None, None

    def close(self):
        self.directory = None
        self.target = None


class Registry:
    def __init__(self, cache):
        self.cache = cache
        self.scope = cache.policy.scope
        self.home = cache.policy.bucket(cache.directory_zone)
        self.store = cache.directory

    def ensure(self, zone, *, create=False):
        bucket = cache_storage.ensure(
            self.cache.launcher, self.cache.policy, zone, self.scope, create=create
        )
        if not bucket:
            raise ValueError("Missing regional runtime bucket")
        return bucket

    def read(self):
        state, version = self.store.read(self.home, INDEX)
        if state is None:
            state = {
                "schema": 1,
                "scope": self.scope,
                "readers": [],
                "runtimes": {},
                "pending": None,
            }
        if (
            state.keys() != {"schema", "scope", "readers", "runtimes", "pending"}
            or state["scope"] != self.scope
            or state["schema"] != 1
            or not isinstance(state["runtimes"], dict)
            or not isinstance(state["readers"], list)
        ):
            raise ValueError("Invalid runtime registry")
        validate_rows(state["runtimes"])
        return state, version

    def update(self, change):
        for _ in range(12):
            state, version = self.read()
            if state["pending"] is not None:
                raise ValueError(
                    "Resume pending runtime collection before using this cache"
                )
            change(state)
            validate_rows(state["runtimes"])
            try:
                self.store.write(self.home, INDEX, state, version)
                return
            except Conflict:
                continue
        raise Conflict("Runtime references kept changing")

    @contextmanager
    def reading(self, zone=None):
        """A crashed reader blocks collection until an operator confirms it is gone."""
        with ThreadPoolExecutor(max_workers=1) as pool:
            target = None
            if zone and self.cache.policy.bucket(zone) != self.home:
                # Only inspect the predicted region. Allocation may use another.
                authorized = Future()
                confirmed = pool.submit(
                    _inspect_target, self.cache, zone, self.scope, authorized
                )
                target = (self.cache.policy.bucket(zone), authorized, confirmed)
            directory = self.ensure(self.cache.directory_zone, create=True)
            token = uuid.uuid4().hex
            self.update(lambda state: state["readers"].append(token))
            reader = _Reader(self.cache, self.scope, directory, target)
            try:
                yield reader
            finally:
                reader.close()
                self.update(lambda state: state["readers"].remove(token))

    def remember(self, manifest, boot, lease):
        """Called only after SSH verified the entire worker receipt. Never promotes."""
        cache_install.validate(manifest)
        region = manifest["region"]
        bucket = self.cache.policy.bucket(region + "-a")
        if any(
            d["bucket"] != bucket or d["identity"]["scope"] != self.scope
            for d in manifest["layers"].values()
        ):
            raise ValueError("Worker receipt outside runtime scope")
        evidence = {
            "region": region,
            "boot": boot,
            "revision": manifest["revision"],
            "kind": manifest["kind"],
            # Keep the stored evidence schema so existing pins retain their IDs.
            "exact": False,
            "layers": {
                runtime_inputs.fingerprint(d["identity"]): runtime_inputs.fingerprint(d)
                for d in manifest["layers"].values()
            },
        }
        key = runtime_inputs.fingerprint(evidence)

        def register(state):
            row = state["runtimes"].setdefault(
                key,
                {
                    "evidence": evidence,
                    "profiles": [],
                    "pin": False,
                    "recovery": False,
                    "retired_at": None,
                    "until": 0,
                    "workers": {},
                },
            )
            row["until"] = max(row["until"], math.ceil(lease["deadline"]))
            row["workers"][lease["name"]] = lease["zone"]

        self.update(register)
        return key


def _protected(row, now):
    return bool(row["profiles"] or row["pin"] or row["recovery"] or row["until"] > now)


def _change(registry, action, runtime, profile, recovery):
    def edit(state):
        rows = state["runtimes"]
        if runtime not in rows:
            raise ValueError("Unknown verified runtime")
        target = rows[runtime]
        if action != "promote":
            target["recovery" if recovery else "pin"] = action == "pin"
            return
        if not profile or not re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9_.-]{0,63}", profile):
            raise ValueError("Expected an environment profile")
        region = target["evidence"]["region"]
        bucket = registry.ensure(region + "-a")
        for key, digest in target["evidence"]["layers"].items():
            _layer(registry, bucket, key, digest)
        if profile in target["profiles"]:
            return
        for row in rows.values():
            if row["evidence"]["region"] == region and profile in row["profiles"]:
                row["profiles"].remove(profile)
                if not row["profiles"]:
                    row["retired_at"] = math.ceil(time.time())
        target["profiles"].append(profile)
        target["retired_at"] = None

    registry.update(edit)


def _layer(registry, bucket, key, digest):
    """Resolve through the same generation and payload checks as a cache hit."""
    from .cache_fill import verified_replica

    path = f"control/{key}.json"
    row, version = registry.store.read(registry.home, path)
    if (
        not row
        or runtime_inputs.fingerprint(row["identity"]) != key
        or row["identity"]["scope"] != registry.scope
        or bucket not in row["replicas"]
        or "job" in row
        or "owner" in row
    ):
        raise ValueError("Missing, busy or unowned runtime layer")
    ref = row["replicas"][bucket]
    if (
        registry.cache.policy.bucket(ref["zone"]) != bucket
        or ref["fingerprint"] != digest
    ):
        raise ValueError("Regional runtime reference changed")
    item = verified_replica(registry.cache, row, bucket)
    return {
        "version": version,
        "files": {
            item["object"]: item["generation"],
            ref["manifest"]: ref["generation"],
        },
    }


def validate_rows(rows):
    """Reject ambiguous ownership or protection before trusting any runtime."""

    def matches(pattern, value):
        return isinstance(value, str) and re.fullmatch(pattern, value)

    def epoch(value):
        return type(value) is int and value >= 0

    if not isinstance(rows, dict) or not all(isinstance(key, str) for key in rows):
        raise ValueError("Invalid runtime inventory")
    current = set()
    for key, row in rows.items():
        if not isinstance(row, dict) or row.keys() != {
            "evidence",
            "profiles",
            "pin",
            "recovery",
            "retired_at",
            "until",
            "workers",
        }:
            raise ValueError("Incomplete runtime record")
        evidence = row["evidence"]
        if (
            not isinstance(evidence, dict)
            or evidence.keys()
            != {"region", "boot", "revision", "kind", "exact", "layers"}
            or not matches(r"[a-z]+(?:-[a-z]+)+[0-9]+", evidence["region"])
            or not isinstance(evidence["boot"], str)
            or not evidence["boot"].strip()
            or not matches("[a-f0-9]{40}", evidence["revision"])
            or evidence["kind"] not in ("cpu", "gpu")
            or type(evidence["exact"]) is not bool
            or not isinstance(evidence["layers"], dict)
            or len(evidence["layers"])
            not in ((1,) if evidence["exact"] else (2, 3, 4, 5))
            or not all(
                matches("[a-f0-9]{64}", layer) and matches("[a-f0-9]{64}", digest)
                for layer, digest in evidence["layers"].items()
            )
            or runtime_inputs.fingerprint(evidence) != key
        ):
            raise ValueError("Invalid runtime evidence")
        region = evidence["region"]
        if (
            type(row["pin"]) is not bool
            or type(row["recovery"]) is not bool
            or not epoch(row["until"])
            or not isinstance(row["profiles"], list)
            or (
                row["retired_at"] is not None
                and (not epoch(row["retired_at"]) or row["profiles"])
            )
            or not isinstance(row["workers"], dict)
            or not all(
                matches(rf"vp-{evidence['kind']}-[0-9]+-[0-9]+", name)
                and matches(rf"{region}-[a-z]", zone)
                for name, zone in row["workers"].items()
            )
        ):
            raise ValueError("Invalid runtime protection")
        for profile in row["profiles"]:
            if (
                not matches(r"[a-zA-Z0-9][a-zA-Z0-9_.-]{0,63}", profile)
                or (region, profile) in current
            ):
                raise ValueError("Invalid or duplicate current runtime profile")
            current.add((region, profile))


def _active(registry, row):
    # A worker can be stopped or extended beyond its initial deadline.
    for name, zone in row["workers"].items():
        vm = registry.cache.launcher.call(
            f"/zones/{zone}/instances/{name}", missing=True
        )
        if vm is not None:
            return True
    return False


def _inventory(registry, state, region, bucket):
    store = registry.store
    objects = store.inventory(bucket, "committed/")
    candidates = store.inventory(bucket, "candidate/")
    now = int(time.time())
    rows = state["runtimes"]
    layers = {}
    keep = set()
    eligible = []
    for key, row in rows.items():
        evidence = row["evidence"]
        if evidence["region"] != region:
            continue
        for layer, digest in evidence["layers"].items():
            if layers.setdefault(layer, digest) != digest:
                raise ValueError("Conflicting runtime layer references")
        protected = bool(state["readers"]) or _protected(row, now)
        if (
            len(eligible) < 16
            and collect(True, True, True, protected, row["retired_at"], now)
            and not _active(registry, row)
        ):
            eligible.append(key)
        else:
            keep.update(evidence["layers"])

    targets = {}
    tracked = set()
    for key, digest in layers.items():
        item = _layer(registry, bucket, key, digest)
        for name, generation in item["files"].items():
            if name not in objects or objects[name]["generation"] != generation:
                raise ValueError("Incomplete or stale regional inventory")
            tracked.add(name)
        if key not in keep:
            targets[key] = item
    return {
        "eligible": eligible,
        "targets": targets,
        "readers": len(state["readers"]),
        "retained_layers": sorted(keep),
        "untracked": sorted(objects.keys() - tracked),
        "candidates": sorted(candidates),
    }


def _detach(registry, bucket, key, item, inventory):
    """Remove the regional locator first, leaving other regions untouched."""
    path = f"control/{key}.json"
    row, version = registry.store.read(registry.home, path)
    if not row or runtime_inputs.fingerprint(row["identity"]) != key:
        raise ValueError("Lost runtime directory record")
    if bucket not in row["replicas"]:
        return
    ref = row["replicas"][bucket]
    manifest = ref["manifest"]
    if (
        not item["files"].keys() <= inventory.keys()
        or version != item["version"]
        or item["files"].get(manifest) != ref["generation"]
        or set(item["files"])
        != {
            manifest,
            manifest.removesuffix(".json")
            + runtime_inputs.archive_suffix(row["identity"]["layer"]),
        }
    ):
        raise Conflict("Runtime directory changed before collection")
    del row["replicas"][bucket]
    if not row["replicas"]:
        row["sha256"] = None
    registry.store.write(registry.home, path, row, version)


def _resume(registry, state, version, bucket):
    """An interrupted delete remains fenced until its immutable receipt is durable."""
    intent = state["pending"]
    expected = runtime_inputs.fingerprint(
        {k: v for k, v in intent.items() if k != "id"}
    )[:32]
    if (
        intent["id"] != expected
        or intent["bucket"] != bucket
        or state["readers"]
        or registry.cache.policy.bucket(intent["region"] + "-a") != bucket
    ):
        raise ValueError("Resume the pending collection in its original region")
    store = registry.store
    receipt = "control/receipts/" + intent["id"] + ".json"
    rows = state["runtimes"]
    selected = set(intent["eligible"])
    if (
        not selected
        or len(selected) != len(intent["eligible"])
        or any(
            k not in rows or rows[k]["evidence"]["region"] != intent["region"]
            for k in selected
        )
    ):
        raise ValueError("Invalid regional collection selection")
    exclusive = set()
    shared = set()
    for key, row in rows.items():
        if row["evidence"]["region"] != intent["region"]:
            continue
        if key in intent["eligible"]:
            if _active(registry, row) or not collect(
                True,
                True,
                True,
                _protected(row, intent["at"]),
                row["retired_at"],
                intent["at"],
            ):
                raise ValueError("Protected runtime in deletion intent")
            exclusive.update(row["evidence"]["layers"])
        else:
            shared.update(row["evidence"]["layers"])
    if exclusive - shared != intent["targets"].keys():
        raise ValueError("Deletion intent does not match runtime references")
    # Check the whole batch before touching even the first payload. Only
    # an already detached pair can be partly absent after an interruption.
    inventory = store.inventory(bucket, "committed/")
    for key, item in intent["targets"].items():
        for name, generation in item["files"].items():
            if not re.fullmatch(
                rf"committed/{key}/[a-f0-9]{{32}}\.(json|tar\.(?:zst|gz))", name
            ):
                raise ValueError("Unexpected deletion target")
            if name in inventory and inventory[name]["generation"] != generation:
                raise Conflict("Runtime generation changed during collection")
    for key, item in intent["targets"].items():
        _detach(registry, bucket, key, item, inventory)
    for item in intent["targets"].values():
        for name, generation in item["files"].items():
            # A retry can find the exact generation already absent.
            store.delete(bucket, name, generation)
    existing, _ = store.read(registry.home, receipt)
    if existing is None:
        store.write(registry.home, receipt, intent, "0")
    elif existing != intent:
        raise ValueError("Conflicting collection receipt")
    for key in intent["eligible"]:
        del rows[key]
    state["pending"] = None
    store.write(registry.home, INDEX, state, version)
    return {"receipt": receipt, "removed": intent}


def _sweep(registry, region, apply):
    bucket = registry.ensure(region + "-a")
    state, version = registry.read()
    info = registry.cache.launcher.call(f"{project.STORAGE}/{bucket}")
    if info.get("versioning", {}).get("enabled"):
        raise ValueError("Collection requires an unversioned runtime bucket")
    soft_delete = int(
        info.get("softDeletePolicy", {}).get("retentionDurationSeconds", 0)
    )
    if state["pending"] is not None:
        if not apply:
            return {"pending": state["pending"]}
        if state["pending"]["soft_delete_seconds"] != soft_delete:
            raise ValueError("Soft delete policy changed during collection")
        return _resume(registry, state, version, bucket)
    report = _inventory(registry, state, region, bucket)
    report["soft_delete_seconds"] = soft_delete
    if not apply or not report["eligible"]:
        return report
    intent = {
        "nonce": uuid.uuid4().hex,
        "bucket": bucket,
        "region": region,
        "at": int(time.time()),
        "eligible": report["eligible"],
        "targets": report["targets"],
        "soft_delete_seconds": report["soft_delete_seconds"],
    }
    intent["id"] = runtime_inputs.fingerprint(intent)[:32]
    if len(json.dumps(intent).encode()) > 64 * 1024:
        raise ValueError("Collection exceeds the receipt size limit")
    # This CAS competes with every pin, promotion and reader acquisition.
    # A lost race never issues a DELETE. No timeout can revive a stale writer.
    state["pending"] = intent
    version = registry.store.write(registry.home, INDEX, state, version)
    report.update(_resume(registry, state, version, bucket))
    return report


def run(
    cache,
    action,
    *,
    runtime=None,
    profile=None,
    recovery=False,
    region=None,
    apply=False,
):
    registry = cache.registry
    registry.ensure(cache.directory_zone)
    if action == "collect":
        return _sweep(registry, region, apply)
    if action in ("promote", "pin", "unpin"):
        _change(registry, action, runtime, profile, recovery)
    elif action != "list":
        raise ValueError("Expected a cache operation")
    return registry.read()[0]
