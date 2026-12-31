"""Check a built wheel offline with python3 tools/check_install.py path/to/wheel.whl."""

import argparse
import json
import shutil
import subprocess
import sys
import tarfile
import tempfile
import zipfile
from email import message_from_bytes
from pathlib import Path

# Run in the tool interpreter first, then with only the extracted worker on sys.path.
PROBE = """
import argparse, json, sys
from pathlib import Path
sys.path[:0] = sys.argv[1:]
from vp import cli, worker

def topics(parser, path=()):
    yield path, parser.prog
    for name, child in parser.operations.items():
        yield from topics(child, (*path, name))
    for action in parser._actions:
        if isinstance(action, argparse._SubParsersAction):
            for name, child in action.choices.items():
                yield from topics(child, (*path, name))

worker.package(Path.cwd())
parser, _ = cli.parse_cli(["cpu"])
print(json.dumps([cli.__file__, list(topics(parser))]))
"""

REQUIRED = {
    "vp/autosave.py",
    "vp/cli.py",
    "vp/preempt.py",
    "vp/nat.yaml",
    "vp/runtime_inputs.py",
    "vp/scripts/cache_tools.py",
    "vp/scripts/cache_install.py",
    "vp/scripts/cache_builder.py",
    "vp/scripts/worker.sh",
    "vp/tunnel.py",
    "vp/scripts/tunnel_tools.py",
    "vp/scripts/desktop-commander.package-lock.json",
}


def require(condition, message):
    if not condition:
        raise RuntimeError(message)


def check_payload(wheel, archive, destination=None):
    """Require both generations of workers to carry the wheel's exact runtime."""
    with zipfile.ZipFile(wheel) as dist, tarfile.open(archive) as tar:
        names = [
            item.filename
            for item in dist.infolist()
            if item.filename.startswith("vp/") and not item.is_dir()
        ]
        retired = {
            "vp/cache_refresh.py",
            "vp/image_recipe.py",
            "vp/seed.py",
            "vp/source_cache.py",
            "vp/scripts/build_image.sh",
            "vp/scripts/build_tools.sh",
            "vp/scripts/check_image.sh",
            "vp/scripts/check_tunnel.sh",
            "vp/scripts/claim_cache.sh",
            "vp/scripts/claim_image.sh",
            "vp/scripts/project_seed.sh",
            "vp/scripts/sync_environment.sh",
        }
        require(not retired.intersection(names), "Wheel ships retired provisioning code")
        missing = REQUIRED.difference(names)
        require(not missing, f"Wheel lacks required resources {sorted(missing)}")
        actual = tar.getnames()
        require(len(set(actual)) == len(actual), "Duplicate worker file")
        require(
            sorted(names) == sorted(actual),
            f"Worker contents differ from wheel {sorted(set(names) ^ set(actual))}",
        )
        for item in tar:
            name = item.name
            require(
                item.isfile() and ".." not in Path(name).parts,
                f"Unsafe worker file {name}",
            )
            source = tar.extractfile(item)
            require(source is not None, f"Unreadable worker file {name}")
            data = source.read()
            require(
                (data or name not in REQUIRED) and data == dist.read(name),
                f"Missing or changed content for {name}",
            )
            if destination:
                path = destination / name
                path.parent.mkdir(parents=True, exist_ok=True)
                with path.open("xb") as output:
                    output.write(data)
    archive.unlink()


def verify(wheel, root):
    home, tools, binaries = root / "home", root / "tools", root / "bin"
    work = root / "outside checkout"
    require(
        not any((p / ".git").exists() for p in work.parents),
        "Use a temporary directory outside the checkout.",
    )
    home.mkdir()
    work.mkdir()
    # An allowlist keeps developer credentials, cloud SDKs and Python paths out.
    env = {
        "HOME": str(home),
        "PATH": str(binaries),
        "UV_TOOL_DIR": str(tools),
        "UV_TOOL_BIN_DIR": str(binaries),
        "UV_CACHE_DIR": str(root / "cache"),
        "PYTHONNOUSERSITE": "1",
        "PYTHONDONTWRITEBYTECODE": "1",
        "PYTHONUTF8": "1",
        "NO_COLOR": "1",
    }

    def run(*args, code=0):
        result = subprocess.run(
            args,
            cwd=work,
            env=env,
            stdin=subprocess.DEVNULL,
            capture_output=True,
            encoding="utf-8",
            timeout=45,
            check=False,
        )
        require(
            result.returncode == code and "Traceback" not in result.stderr,
            f"{Path(args[0]).name} exited {result.returncode}, expected {code}. {result.stderr}",
        )
        return result

    uv = shutil.which("uv")
    require(uv, "Install uv to run the wheel checks.")
    run(
        str(Path(uv).resolve()),
        "tool",
        "install",
        "--quiet",
        "--offline",
        "--no-config",
        "--no-index",
        "--no-python-downloads",
        "--python",
        sys.executable,
        str(wheel),
    )
    (python,) = tools.glob("*/bin/python")
    cli = binaries / "vp"
    with zipfile.ZipFile(wheel) as dist:
        (metadata,) = (
            name for name in dist.namelist() if name.endswith(".dist-info/METADATA")
        )
        version = "vp " + message_from_bytes(dist.read(metadata))["Version"]
    require(
        run(cli, "--version").stdout.strip() == version, "Unexpected installed version"
    )
    entry, topics = json.loads(run(python, "-IB", "-c", PROBE).stdout)
    require(Path(entry).resolve().is_relative_to(tools), "Imported CLI outside uv tool")
    for path, prog in topics:
        page = run(cli, "help", *path).stdout
        require(
            f"usage: {prog} " in page
            and "\nExamples\n" in page
            and run(cli, *path, "--help").stdout == page,
            f"Help mismatch for {prog}",
        )
    require(run(cli).stdout == run(cli, "help").stdout, "Bare CLI differs from help")
    require(
        "Unknown command" in run(cli, "unknown", code=2).stderr, "Missing usage error"
    )
    require(
        "--bad-option" in run(cli, "cpu", "--bad-option", code=2).stderr,
        "Missing invalid option",
    )
    doctor = run(cli, "doctor", "gcp", code=1).stdout
    fix = "https://cloud.google.com/sdk/docs/install"
    require(
        "Install gcloud" in doctor and fix in doctor, "Missing Google Cloud CLI remedy"
    )
    report = json.loads(run(cli, "doctor", "gcp", "--json", code=1).stdout)
    require(
        report["ok"] is False
        and any(
            row["status"] == "error" and row["fix"] == fix for row in report["checks"]
        ),
        "Missing structured Google Cloud CLI remedy",
    )

    worker = root / "worker"
    archive = work / "worker.tar"
    check_payload(wheel, archive, worker)
    script = worker / "vp/cli.py"
    nested = (sys.executable, "-ISB")
    require(
        run(*nested, script, "--version").stdout.strip() == version,
        "Worker version differs",
    )
    entry, pages = json.loads(run(*nested, "-c", PROBE, worker).stdout)
    require(
        Path(entry) == script and pages == topics,
        "Nested CLI differs from installed CLI",
    )
    check_payload(wheel, archive)
    print(
        f"{version} passed offline install, {len(topics)} help pages, diagnostics and nested worker checks."
    )


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("wheel", type=Path)
    wheel = parser.parse_args().wheel.resolve()
    if not wheel.is_file() or wheel.suffix != ".whl":
        parser.error("Supply one built wheel (.whl).")
    try:
        with tempfile.TemporaryDirectory(prefix="vp-install-") as temp:
            verify(wheel, Path(temp).resolve())
    except (RuntimeError, OSError, ValueError, subprocess.SubprocessError) as error:
        sys.exit(f"Install check failed. {error}")
