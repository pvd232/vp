"""Build the shared offline bootstrap in Cloud Build and expose it on workers."""

import os
import re
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

TOOLS = ("git", "curl", "rsync", "zstd", "uv")


def run(*args, **options):
    subprocess.run(args, check=True, **options)


def build():
    """No project checkout, user code or GitHub credentials enter this step."""
    if not shutil.which("rsync"):
        run("apt-get", "update", "-qq")
        run("apt-get", "install", "-y", "--no-install-recommends", "rsync")
    with tempfile.TemporaryDirectory() as scratch:
        root = Path(scratch) / "tools"
        for name in ("bin", "lib", "programs"):
            (root / name).mkdir(parents=True)
        for name in TOOLS:
            shutil.copy(shutil.which(name), root / "programs" / name)
            wrapper = root / "bin" / name
            wrapper.write_text(
                "#!/bin/sh\n"
                'root=$(dirname "$(dirname "$(readlink -f "$0")")")\n'
                'export LD_LIBRARY_PATH="$root/lib"\n'
                + (
                    'export GIT_EXEC_PATH="$root/git-core" GIT_TEMPLATE_DIR="$root/templates"\n'
                    if name == "git"
                    else ""
                )
                + f'exec "$root/programs/{name}" "$@"\n'
            )
            wrapper.chmod(0o755)
        # Preserve Git's hard-linked helpers without duplicating its binary.
        run("cp", "-a", "/usr/lib/git-core", root)
        run("cp", "-a", "/usr/share/git-core/templates", root)
        for binary in [
            *sorted((root / "programs").iterdir()),
            root / "git-core/git-remote-https",
        ]:
            output = subprocess.check_output(["ldd", binary], text=True)
            for soname, path in re.findall(r"(\S+) => (/\S+)", output):
                # Use the guest's glibc and dynamic loader together.
                if not re.fullmatch(r"lib(c|m|pthread|dl|rt|resolv)\.so\.\d+", soname):
                    shutil.copy(path, root / "lib" / soname)
        run(
            "tar",
            "--dereference",
            "--sort=name",
            "--mtime=@0",
            "--owner=0",
            "--group=0",
            "-czf",
            "candidate.tar.zst",
            "-C",
            scratch,
            "tools",
        )


def verify():
    """Replay the actual candidate before the standard builder publishes it."""
    with tempfile.TemporaryDirectory() as scratch:
        run("tar", "-xzf", "candidate.tar.zst", "-C", scratch)
        check(Path(scratch) / "tools/bin")


def check(directory):
    for name in TOOLS:
        run(directory / name, "--version", stdout=subprocess.DEVNULL)
    helpers = subprocess.check_output([directory / "git", "--exec-path"], text=True)
    if not os.access(Path(helpers.strip()) / "git-remote-https", os.X_OK):
        raise ValueError("Incomplete offline Git installation")


def activate(directory):
    """Only link tools from a verified and promoted regional extraction."""
    tools = directory / "tools/bin"
    check(tools)
    destination = Path.home() / ".local/bin"
    destination.mkdir(parents=True, exist_ok=True)
    for name in TOOLS:
        link = destination / name
        if not link.is_symlink() or link.readlink() != tools / name:
            link.symlink_to(tools / name)


if __name__ == "__main__":
    {"build": build, "verify": verify}[sys.argv[1]]()
