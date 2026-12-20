#!/usr/bin/env bash
# Install native prerequisites only for locked Git and source archive dependencies.
set -euo pipefail
[[ -f uv.lock ]] || exit 0
tools=$(python3 -I - <<'PY'
import tomllib
from pathlib import Path
from urllib.parse import urlsplit

for package in tomllib.loads(Path("uv.lock").read_text()).get("package", []):
    source = package.get("source", {})
    url = source.get("url", "")
    if "git" in source or (url and not urlsplit(url).path.endswith(".whl")):
        print("native")
        if package["name"] == "viper-provenance":
            print("lean")
PY
)
[[ -n $tools ]] || exit 0
packages=()
command -v git >/dev/null || packages+=(git)
if ! command -v cc >/dev/null || ! command -v make >/dev/null; then
    packages+=(build-essential)
fi
if [[ $tools == *lean* ]]; then
    command -v clang >/dev/null || packages+=(clang)
    command -v lake >/dev/null || packages+=(elan zstd)
fi
if (( ${#packages[@]} )); then
    sudo -n apt-get -o DPkg::Lock::Timeout=120 update -qq
    sudo -n env DEBIAN_FRONTEND=noninteractive apt-get -o DPkg::Lock::Timeout=120 install -y --no-install-recommends "${packages[@]}"
fi
