"""Trusted image entry point. The checkout runs only inside disposable containers."""

import hashlib
import json
import os
import subprocess
import sys
import tarfile
import tempfile
from contextlib import contextmanager
from pathlib import Path

CANDIDATE = Path("candidate.tar.zst")
HOME = Path("/home/runner")


def run(*args, **options):
    return subprocess.run(args, check=True, **options)


def fetch(inputs):
    """Fetch commits into fresh bare repos. Never store GitHub credentials in Git."""
    for key in ("source", "viper"):
        if key not in inputs:
            continue
        pin = inputs[key]
        with tempfile.TemporaryDirectory() as directory:
            git = ["git", "-C", directory]
            run(*git, "init", "-q", "--bare")
            environment = dict(os.environ, GIT_TERMINAL_PROMPT="0")
            if "VP_TOKEN" in environment:
                environment.update(
                    GIT_CONFIG_COUNT="1",
                    GIT_CONFIG_KEY_0="credential.helper",
                    GIT_CONFIG_VALUE_0='!f() { echo username=x-access-token; echo "password=$VP_TOKEN"; }; f',
                )
            ref = "refs/heads/vp-" + key
            run(
                *git,
                "-c",
                "http.followRedirects=false",
                "fetch",
                "--no-tags",
                f"https://github.com/{pin['repository']}.git",
                pin["revision"] + ":" + ref,
                env=environment,
            )
            run(*git, "bundle", "create", Path(key + ".bundle").resolve(), ref)


@contextmanager
def network(online, image):
    """A trusted container owns the filter. The runner cannot change it."""
    if not online:
        yield "none"
        return
    net = run(
        "docker",
        "run",
        "--detach",
        "--rm",
        "--network=bridge",
        "--sysctl=net.ipv6.conf.all.disable_ipv6=1",
        "--cap-add=NET_ADMIN",
        "--dns=8.8.8.8",
        image,
        "sleep",
        "3600",
        capture_output=True,
        text=True,
    ).stdout.strip()
    try:
        # Deny metadata, private networks and host services before starting user code.
        for block in (
            "0.0.0.0/8",
            "10.0.0.0/8",
            "100.64.0.0/10",
            "127.0.0.0/8",
            "169.254.0.0/16",
            "172.16.0.0/12",
            "192.168.0.0/16",
        ):
            run(
                "docker",
                "exec",
                net,
                "iptables",
                "-A",
                "OUTPUT",
                "-d",
                block,
                "-j",
                "REJECT",
            )
        yield "container:" + net
    finally:
        run("docker", "rm", "-f", net)


def sandbox(inputs, verify):
    """Stream only bundles and, on replay, the precise bytes awaiting upload."""
    image = inputs["image"]
    paths = [Path(k + ".bundle") for k in ("source", "viper") if k in inputs]
    if verify:
        paths.append(CANDIDATE)
    online = not verify and inputs["layer"] != "source"
    with network(online, image) as net, tempfile.TemporaryFile() as stream:
        with tarfile.open(fileobj=stream, mode="w") as archive:
            for path in paths:
                archive.add(path)
        stream.seek(0)
        command = [
            "docker",
            "run",
            "--rm",
            "-i",
            "--network=" + net,
            "--user=10001:10001",
            "--cap-drop=ALL",
            "--security-opt=no-new-privileges",
            "--workdir",
            str(HOME),
            "--env",
            "HOME=" + str(HOME),
            image,
            "python3",
            "-I",
            "/opt/vp/cache_builder.py",
            "replay" if verify else "prepare",
            json.dumps(inputs),
        ]
        if verify:
            run(*command, stdin=stream)
        else:
            with CANDIDATE.open("xb") as output:
                run(*command, stdin=stream, stdout=output)


def checkout(inputs, key):
    path = HOME / key
    run("git", "clone", "-q", "--branch", "vp-" + key, HOME / (key + ".bundle"), path)
    head = run("git", "-C", path, "rev-parse", "HEAD", capture_output=True, text=True)
    if head.stdout.strip() != inputs[key]["revision"]:
        raise ValueError("Unexpected Git checkout")


def python_layer(inputs, verify):
    if "viper_git" in inputs:
        run(
            "git",
            "config",
            "--global",
            "url.file:///home/runner/viper/.git.insteadOf",
            inputs["viper_git"],
        )
    os.environ.update(
        UV_CACHE_DIR=str(HOME / "cache"),
        UV_PYTHON_INSTALL_DIR=str(HOME / "python"),
        UV_PROJECT_ENVIRONMENT=str(HOME / "check"),
        UV_LINK_MODE="hardlink",
    )
    if verify:
        os.environ["UV_OFFLINE"] = "1"
    run("uv", "python", "install", "--no-bin", cwd=HOME / "source", stdout=sys.stderr)
    run("uv", "sync", "--locked", cwd=HOME / "source", stdout=sys.stderr)
    run("uv", "pip", "check", "--python", HOME / "check/bin/python", stdout=sys.stderr)
    return ["cache", "python"]


def lean_layer(inputs, verify):
    root = "source" if inputs["layer"] == "lean/project-lake" else "viper"
    directory = HOME / root / "lean"
    if not verify:
        run(
            "bash",
            "/opt/vp/install_lean.sh",
            (directory / "lean-toolchain").read_text().strip(),
            stdout=sys.stderr,
        )
    run(
        HOME / ".elan/bin/lake",
        *(["--no-build"] if verify else []),
        "build",
        *inputs["targets"],
        cwd=directory,
        stdout=sys.stderr,
    )
    return [".elan", root + "/lean/.lake"]


def inside(inputs, verify):
    """Only the unprivileged, credential-free runner unpacks candidate bytes."""
    run("tar", "-xf", "-")
    source_only = inputs["layer"] == "source"
    if verify and source_only:
        for bundle in HOME.glob("*.bundle"):
            bundle.unlink()
        run("tar", "--zstd", "-xf", CANDIDATE)
    files = []
    for key in ("source", "viper"):
        if key in inputs:
            checkout(inputs, key)
            files.append(key + ".bundle")
    if verify and not source_only:
        run("tar", "--zstd", "-xf", CANDIDATE)
    if inputs["layer"] == "python":
        files = python_layer(inputs, verify)
    elif not source_only:
        files = lean_layer(inputs, verify)
    if not verify:
        run(
            "tar",
            "--zstd",
            "--sort=name",
            "--mtime=@0",
            "--owner=0",
            "--group=0",
            "-cf",
            "-",
            *files,
        )


def publish(destination):
    from google.cloud import storage

    blob = storage.Client().bucket(destination["bucket"]).blob(destination["object"])
    with CANDIDATE.open("rb") as stream:
        digest = hashlib.file_digest(stream, "sha256").hexdigest()
        size = os.fstat(stream.fileno()).st_size
    if not size:
        raise ValueError("Empty runtime candidate")
    blob.upload_from_filename(str(CANDIDATE), if_generation_match=0, checksum="crc32c")
    receipt = {"generation": str(blob.generation), "size": size, "sha256": digest}
    (Path(os.environ["BUILDER_OUTPUT"]) / "output").write_text(json.dumps(receipt))


if __name__ == "__main__":
    step, data = sys.argv[1], json.loads(sys.argv[2])
    if step == "fetch":
        fetch(data)
    elif step in ("build", "verify"):
        sandbox(data, step == "verify")
    elif step in ("prepare", "replay"):
        inside(data, step == "replay")
    elif step == "publish":
        publish(data)
    else:
        raise ValueError("Unknown runtime build step")
