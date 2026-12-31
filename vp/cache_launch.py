"""Resolve an operator-approved runtime for each actual placement before VM insertion."""

import fcntl
import json
import os
import re
import stat
import subprocess
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from pathlib import Path

from . import (
    cache_access,
    cache_fill,
    cache_storage,
    leases,
    progress,
    runtime,
    runtime_inputs,
)
from .scripts import cache_install

ROOT = Path.home() / ".config" / "vp" / "runtime"


def configured(cloud, source):
    """Look only in the launcher's configuration, never in a project checkout."""
    return profile(cloud, runtime.audience(cloud, source))


def profile(cloud, scope):
    if not re.fullmatch("[a-f0-9]{64}", scope):
        raise ValueError("Expected a runtime scope")
    path = ROOT / (scope + ".json")
    try:
        directory = ROOT.lstat()
    except FileNotFoundError:
        raise ValueError(f"Missing runtime profile. Configure {path}") from None
    if (
        not stat.S_ISDIR(directory.st_mode)
        or directory.st_uid != os.getuid()
        or directory.st_mode & 0o022
    ):
        raise ValueError("Expected an owner-controlled runtime directory")
    try:
        info = path.lstat()
    except FileNotFoundError:
        raise ValueError(f"Missing runtime profile. Configure {path}") from None
    if (
        not stat.S_ISREG(info.st_mode)
        or info.st_uid != os.getuid()
        or info.st_mode & 0o022
    ):
        raise ValueError("Expected an owner-controlled runtime configuration")
    data = json.loads(path.read_bytes())
    policy = cache_storage.Policy(**data["policy"])
    cache_storage.validate(cloud, policy, scope)
    policy.bucket(data["directory_zone"])
    publisher = cache_access.Principal(cloud, policy.publisher)
    return cache_fill.Cache(
        cloud,
        publisher,
        policy,
        data["directory_zone"],
        data["image"],
        github_secret=data.get("github_secret"),
    )


def admissible(private, same_region, boot_matches, required, available):
    return (
        private
        and same_region
        and boot_matches
        and cache_fill.REQUIRED <= set(required) == set(available)
    )


class Launch:
    def __init__(self, cache, source, request, selection, plan):
        self.cache = cache
        self.source = source
        self.request = request
        self.selection = selection
        self.plan = plan
        self.layers = plan["layers"].keys() - {"system", "inputs"}
        if (
            not plan.get("image_id")
            or not cache_fill.REQUIRED <= self.layers <= cache_fill.LAYERS
        ):
            raise ValueError("Incomplete regional runtime plan")
        self.manifest = None
        self.elapsed = 0.0
        self.prepared_at = None

    @contextmanager
    def _warming(self):
        """Overlap the publisher's TLS handshakes with bucket verification."""
        progress.stage("Checking regional runtime")
        connections = self.cache.objects.cloud.connections
        # Each layer has one manifest and one archive metadata read.
        count = 2 * len(self.layers)
        with ThreadPoolExecutor(max_workers=count) as pool:
            sockets = [pool.submit(connections.prime_storage) for _ in range(count)]
            yield
            for task in sockets:
                task.result()

    @contextmanager
    def reading(self, zone):
        with self._warming(), self.cache.registry.reading(zone) as reader:
            yield reader

    def _resolve(self, zone, *, preview, reader=None):
        layers = self.cache.resolve(
            self.source,
            self.request,
            self.selection,
            zone,
            self.layers,
            preview=preview,
            reader=reader,
            plan=self.plan,
        )
        if not preview and layers.keys() != self.layers:
            raise ValueError("Incomplete regional runtime")
        for name, item in layers.items():
            if (
                not item
                or item["identity"]["image"] != self.cache.image
                or item["identity"]["key"] != self.plan["layers"][name]["key"]
                or item["identity"]["scope"] != self.plan["scope"]
                or item["identity"]["layer"] != name
                or item["bucket"] != self.cache.policy.bucket(zone)
            ):
                raise ValueError("Regional layer differs from the selected launch")
        return layers

    def preview(self, zone, report):
        with self._warming():
            found = self._resolve(zone, preview=True)
        for name in self.layers:
            row = report["layers"][name]
            if name in found:
                row.update(
                    action="reuse",
                    reason="Verified regional manifest",
                    expected_bytes=found[name]["size"],
                    cost_usd=0,
                    quote_reason=None,
                )
            else:
                row.update(
                    action="missing",
                    reason="Regional copy or build needed",
                    expected_bytes=None,
                    cost_usd=None,
                    quote_reason="Fill cost unknown",
                )

    def prepare(self, zone, *, reader=None):
        """Re-resolve on a region change. A forecast refresh within a region can reuse the result."""
        region = zone.rsplit("-", 1)[0]
        if self.manifest and self.manifest["region"] == region:
            return
        start = time.monotonic()
        layers = self._resolve(zone, preview=False, reader=reader)
        self.prepared_at = time.monotonic()
        self.elapsed += self.prepared_at - start
        manifest = {
            "kind": self.request.kind,
            "region": region,
            "revision": self.source.revision,
            "layers": layers,
        }

        cache_install.validate(manifest)
        self.manifest = manifest

    def admitted(self, lease):
        if not self.manifest or not admissible(
            lease["network"].get("private_google_access") is True,
            self.manifest["region"] == lease["zone"].rsplit("-", 1)[0],
            lease["image"] == self.plan["image"],
            self.layers,
            self.manifest["layers"],
        ):
            raise RuntimeError("Worker lease does not match prepared runtime")
        self.lease = lease
        return self.manifest

    def finish(self, host, report):
        _, ssh, flags = host
        raw = subprocess.check_output(
            [*ssh, "--command=cat ~/.vp/runtime-ready.json", *flags],
            stdin=subprocess.DEVNULL,
            timeout=45,
        )
        ready = json.loads(raw)
        manifest = self.manifest
        keys = {
            name: entry["identity"]["key"] for name, entry in manifest["layers"].items()
        }
        if (
            ready.get("verified") is not True
            or ready.get("fingerprint") != runtime_inputs.fingerprint(manifest)
            or ready.get("layers") != keys
            or any(ready.get(k) != manifest[k] for k in ("kind", "revision", "region"))
            or manifest["kind"] == "gpu"
            and ready.get("cuda_ready") is not True
        ):
            raise RuntimeError("Worker did not confirm the prepared runtime")
        for name, entry in manifest["layers"].items():
            report["layers"][name].update(
                action="reuse",
                reason="Worker verified regional archive",
                expected_bytes=entry["size"],
                cost_usd=0,
                quote_reason=None,
                generation=entry["generation"],
                sha256=entry["sha256"],
                build=entry["build"],
            )
        report.update(
            runtime_id=self.cache.registry.remember(
                manifest, self.plan["image_id"], self.lease
            ),
            preparation_seconds=round(self.elapsed, 3),
            build_wait_seconds=round(self.cache.build_seconds, 3),
            provisioning_seconds=round(time.monotonic() - self.prepared_at, 3),
            worker=ready,
        )
        # A restart must distinguish this disk from pre-regional project images.
        path = leases.path_for(self.lease["name"], self.lease["owner"])
        with path.with_suffix(".lock").open("a") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            current = json.loads(path.read_bytes())
            if current["status"] != "allocated" or any(
                current[key] != self.lease[key] for key in ("lease", "id", "disk_id")
            ):
                raise RuntimeError("Worker changed during runtime verification")
            current["runtime_id"] = report["runtime_id"]
            leases.save(current)
            self.lease["runtime_id"] = report["runtime_id"]
