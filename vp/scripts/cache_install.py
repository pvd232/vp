"""Install only the regional generations selected by the trusted launcher."""

import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import tarfile
import tempfile
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

if not __package__:
    sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from vp import runtime_inputs
from vp.cache_transport import download
from vp.scripts import cache_tools

ROOTS = {
    "source": ("source.bundle", "viper.bundle"),
    "tools": ("tools",),
    "python": ("python", "cache"),
    "lean/project-lake": (".elan", "source/lean/.lake"),
    "lean/viper-lake": (".elan", "viper/lean/.lake"),
}
BLOCK = 1024**2
RESERVE = 512 * BLOCK


def validate(plan):
    layers = plan["layers"]
    if (
        plan.keys() != {"kind", "region", "revision", "layers"}
        or plan["kind"] not in ("cpu", "gpu")
        or not re.fullmatch("[a-f0-9]{40}", plan["revision"])
        or not re.fullmatch("[a-z]+(?:-[a-z]+)+[0-9]+", plan["region"])
        or not layers.keys() <= ROOTS.keys()
        or not {"source", "tools", "python"} <= layers.keys()
    ):
        raise ValueError("Incomplete runtime plan")
    source = layers["source"]
    for name, desc in layers.items():
        identity = desc["identity"]
        prefix = "committed/" + runtime_inputs.fingerprint(identity) + "/"
        if (
            identity["schema"] != 1
            or identity["layer"] != name
            or identity["scope"] != source["identity"]["scope"]
            or identity["image"] != source["identity"]["image"]
            or not re.fullmatch("[a-f0-9]{64}", identity["key"])
            or not re.fullmatch("[a-f0-9]{64}", identity["scope"])
            or desc["bucket"] != source["bucket"]
            or not re.fullmatch("vp-runtime-[a-f0-9]{40}", desc["bucket"])
            or not re.fullmatch(
                prefix
                + r"[a-f0-9]{32}"
                + re.escape(runtime_inputs.archive_suffix(name)),
                desc["object"],
            )
            or not re.fullmatch("[1-9][0-9]{0,18}", desc["generation"])
            or not re.fullmatch("[a-f0-9]{64}", desc["sha256"])
            or type(desc["size"]) is not int
            or not 0 < desc["size"] <= 5 * 1024**4
        ):
            raise ValueError("Invalid regional layer descriptor")


class Member(tarfile.TarInfo):
    """Bound metadata *before* tarfile consumes a long name or sparse map."""

    @classmethod
    def fromtarfile(cls, archive):
        try:
            return super().fromtarfile(archive)
        except tarfile.InvalidHeaderError as exc:
            # The default parser can treat a bad checksum after a valid file as EOF.
            raise ValueError("Invalid archive header") from exc

    def _proc_member(self, archive):
        if (
            self.size < 0
            or self.type == tarfile.GNUTYPE_SPARSE
            or (not self.isfile() and self.size > BLOCK)
        ):
            raise ValueError("Invalid archive metadata")
        return super()._proc_member(archive)


def link_target(layer, member):
    """Relocate uv's interpreter alias without creating an absolute link."""
    target = member.linkname
    if not os.path.isabs(target):
        return target
    alias = re.fullmatch(r"python/cpython-(3\.[0-9]+)-linux-x86_64-gnu", member.name)
    if layer == "python" and alias:
        version = re.escape(alias[1])
        if re.fullmatch(
            rf"/home/runner/python/cpython-{version}\.[0-9]+-linux-x86_64-gnu", target
        ):
            return Path(target).name
    raise ValueError("Unexpected absolute archive link")


def extract(stream, directory, layer, budget):
    """No symlink exists until all file writes and hard links have finished."""
    seen = set()
    links = {}
    with tarfile.open(
        fileobj=stream, mode="r|", tarinfo=Member, bufsize=128 * 1024
    ) as archive:
        for member in archive:
            archive.members.clear()
            name = member.name
            if (
                not any(
                    name == key or name.startswith(key + "/") for key in ROOTS[layer]
                )
                or len(name) > 4096
                or len(member.linkname) > 4096
                or any(part in ("", ".", "..") for part in name.split("/"))
                or name in seen
                or len(seen) >= 500_000
                or member.issparse()
                or member.size < 0
                or member.size > budget
            ):
                raise ValueError("Unsafe or oversized archive member")
            if len(seen) % 1024 == 0:
                budget = min(budget, shutil.disk_usage(directory).free - RESERVE)
                if member.size > budget:
                    raise ValueError("Insufficient disk space for runtime")
            seen.add(name)
            path = directory / name
            path.parent.mkdir(parents=True, exist_ok=True)
            if member.isdir():
                path.mkdir(exist_ok=True)
            elif member.isfile():
                with archive.extractfile(member) as src, path.open("xb") as target:
                    shutil.copyfileobj(src, target, BLOCK)
                budget -= member.size
                path.chmod(0o700 if member.mode & 0o111 else 0o600)
            elif layer != "source" and member.issym():
                links[path] = link_target(layer, member)
            elif layer != "source" and member.islnk() and member.linkname in seen:
                target = directory / member.linkname
                if not target.is_file():
                    raise ValueError("Invalid hard link")
                os.link(target, path)
            else:
                raise ValueError("Unexpected archive entry")
        tail = archive.fileobj.read(tarfile.RECORDSIZE + 1)
        if len(tail) < 512 or len(tail) > tarfile.RECORDSIZE or any(tail):
            raise ValueError("Incomplete archive or trailing data")
    for path, target in links.items():
        path.symlink_to(target)
    for path in links:
        path.resolve(strict=True).relative_to(directory)
    if layer == "source":
        if not (directory / "source.bundle").is_file() or not seen <= set(ROOTS[layer]):
            raise ValueError("Expected source bundles only")
    else:
        for key in ROOTS[layer]:
            root = directory / key
            if root.is_symlink() or not root.is_dir():
                raise ValueError("Missing runtime directory")


def _feed(stream, sink, desc, saved):
    start = time.monotonic()
    digest = hashlib.sha256()
    count = 0
    with sink:
        while block := stream.read(BLOCK):
            count += len(block)
            if count > desc["size"]:
                raise ValueError("Oversized runtime archive")
            digest.update(block)
            sink.write(block)
            if saved:
                saved.write(block)
    if count != desc["size"] or digest.hexdigest() != desc["sha256"]:
        raise ValueError("Runtime size or SHA-256 mismatch")
    return time.monotonic() - start


def materialize(desc, pending, blobs):
    """Replay local compressed bytes under the same checks as a cold transfer."""
    directory = pending / desc["identity"]["layer"]
    directory.mkdir(parents=True)
    blob = blobs / desc["sha256"]
    local = blob.exists()
    if blob.is_symlink() or local and not blob.is_file():
        raise ValueError("Invalid local archive")
    budget = (
        shutil.disk_usage(directory).free - RESERVE - (0 if local else desc["size"])
    )
    if budget <= 0:
        raise ValueError("Insufficient disk space for runtime")
    start = time.monotonic()
    # The base image only needs gzip. Use the verified tools layer for zstd.
    if desc["identity"]["layer"] == "tools":
        command = ["gzip", "-dc"]
    else:
        command = [
            pending / "tools/tools/bin/zstd",
            "-dq",
            "--memory=128MB",
            "--stdout",
        ]
    with (
        blob.open("rb") if local else download(desc) as stream,
        tempfile.NamedTemporaryFile(dir=blobs, delete=False) as saved,
    ):
        partial = Path(saved.name)
        try:
            with (
                subprocess.Popen(
                    command,
                    stdin=subprocess.PIPE,
                    stdout=subprocess.PIPE,
                ) as decoder,
                ThreadPoolExecutor(max_workers=1) as pool,
            ):
                feeder = pool.submit(
                    _feed, stream, decoder.stdin, desc, None if local else saved
                )
                try:
                    extract(
                        decoder.stdout, directory, desc["identity"]["layer"], budget
                    )
                    transfer = feeder.result()
                    if decoder.wait() != 0:
                        raise ValueError("Corrupt runtime archive")
                finally:
                    if decoder.poll() is None:
                        decoder.kill()
            if not local:
                saved.close()
                partial.replace(blob)
        finally:
            partial.unlink(missing_ok=True)
    return {
        "local": local,
        "read_s": transfer,
        "read_and_extract_s": time.monotonic() - start,
    }


def _write(path, data):
    with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as file:
        file.write(json.dumps(data).encode())
    os.replace(file.name, path)


def _link(target, path):
    path.parent.mkdir(parents=True, exist_ok=True)
    if path.is_symlink() and path.readlink() == target:
        return
    path.symlink_to(target)


def stage(plan, infra, state):
    """Expose the complete set together. The worker never imports partial files."""
    (state / "runtime-ready.json").unlink(missing_ok=True)
    blobs = state / "archives"
    blobs.mkdir(exist_ok=True)
    if blobs.is_symlink():
        raise ValueError("Invalid archive directory")
    with tempfile.TemporaryDirectory(dir=state) as temp:
        pending = Path(temp)
        timings = {}
        layers = plan["layers"]
        # Materialize and authenticate the decoder before executing it.
        timings["tools"] = materialize(layers["tools"], pending, blobs)
        for name, desc in layers.items():
            if name != "tools":
                timings[name] = materialize(desc, pending, blobs)
        _write(pending / "receipt.json", {"plan": plan, "timings": timings})
        complete = state / ("runtime-" + pending.name)
        pending.rename(complete)
    link = state / ("link-" + pending.name)
    link.symlink_to(complete)
    link.replace(state / "current")
    cache_tools.activate(state / "current/tools")
    source = state / "current/source"
    for key in ROOTS["source"]:
        if (source / key).is_file():
            _link(source / key, infra / key)


CUDA = """
import torch
x = torch.ones((32,32), device='cuda')
product = x @ x
torch.cuda.synchronize()
if not bool((product == 32).all()):
    raise RuntimeError('CUDA product failed')
"""


def install(root, current, layers):
    identity = runtime_inputs.current_identity(root)
    targets = runtime_inputs.builds(root, identity) if identity else []
    if set(layers) != {
        "source",
        "python",
        "tools",
        *("lean/" + name for _, _, name in targets),
    }:
        raise ValueError("Lean layers do not match the committed project")
    home = Path.home()
    _link(current / "python/python", home / ".local/share/uv/python")
    _link(current / "python/cache", home / ".cache/uv")
    for directory, _, name in targets:
        if directory.resolve() != directory:
            raise ValueError("Unexpected Lean directory")
        layer = current / "lean" / name
        key = "viper" if name == "viper-lake" else "source"
        _link(layer / key / "lean/.lake", directory / ".lake")
    if targets:
        _link(current / "lean" / targets[0][2] / ".elan", home / ".elan")
    subprocess.run(["uv", "sync", "--locked", "--offline"], check=True, cwd=root)
    for directory, selected, _ in targets:
        runtime_inputs.lake_build(directory, selected)
    subprocess.run(
        [
            sys.executable,
            "-IB",
            Path(runtime_inputs.__file__).with_name("environment.py"),
            "--python",
        ],
        cwd=root,
        check=True,
    )


def verify(plan, root, state):
    (state / "runtime-ready.json").unlink(missing_ok=True)
    started = time.monotonic()
    current = state / "current"
    receipt = json.loads((current / "receipt.json").read_bytes())
    if (
        receipt["plan"] != plan
        or runtime_inputs.git(root, "rev-parse", "HEAD").decode().strip()
        != plan["revision"]
    ):
        raise ValueError("Runtime receipt or checkout changed")
    install(root, current, plan["layers"])
    python = root / ".venv/bin/python"
    subprocess.run(
        ["uv", "pip", "check", "--offline", "--python", python], cwd=root, check=True
    )
    gpu = plan["kind"] == "gpu"
    if gpu:
        subprocess.run([python, "-IB", "-c", CUDA], cwd=root, check=True)
    _write(
        state / "runtime-ready.json",
        {
            "verified": True,
            "fingerprint": runtime_inputs.fingerprint(plan),
            "kind": plan["kind"],
            "revision": plan["revision"],
            "region": plan["region"],
            "cuda_ready": gpu,
            "layers": {
                name: d["identity"]["key"] for name, d in plan["layers"].items()
            },
            "timings": {
                "layers": receipt["timings"],
                "verify_s": time.monotonic() - started,
            },
        },
    )


if __name__ == "__main__":
    action, path = sys.argv[1], Path(sys.argv[2]).resolve()
    selected = json.loads(path.read_bytes())
    validate(selected)
    state = Path.home() / ".vp"
    state.mkdir(mode=0o700, exist_ok=True)
    if state.is_symlink():
        raise ValueError("Invalid runtime state directory")
    if action == "stage":
        stage(selected, path.parent, state)
    elif action == "verify":
        verify(selected, Path.cwd(), state)
    elif action == "restore":
        from vp import restore

        restore.on_worker(
            json.loads(path.with_name("recovery.json").read_bytes()),
            selected["revision"],
        )
    else:
        raise ValueError("Unexpected runtime install phase")
