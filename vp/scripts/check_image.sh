#!/usr/bin/env bash
# Prime the seed on Debian, then repeat the same sync offline on a fresh Ubuntu VM.
set -euo pipefail
case ${1:-verify} in
    seed)
        bash "$(dirname "$0")/build_tools.sh"
        export PATH="$PWD:$PATH"
        export UV_PYTHON_INSTALL_DIR="$2/python" UV_CACHE_DIR="$2/cache"
        export UV_PROJECT_ENVIRONMENT="$2/check" UV_LINK_MODE=hardlink
        ;;
    verify)
        for tool in git curl python3 uv zstd; do command -v "$tool"; done
        [[ -d /opt/vp-seed && ! -e "$HOME/.cache/uv" ]]
        bash claim_image.sh
        export UV_OFFLINE=1 UV_PROJECT_ENVIRONMENT="$PWD/.venv"
        ;;
    *) exit 2 ;;
esac
uv python install --no-bin
uv sync --locked --no-install-project --quiet

# Include the project's build dependencies without executing the build backend.
python3 -I - <<'PYTHON'
import os
import subprocess
import tomllib
from pathlib import Path

project = tomllib.loads(Path("pyproject.toml").read_text())
requirements = project.get("build-system", {}).get("requires", [])
if requirements:
    env = Path(os.environ["UV_PROJECT_ENVIRONMENT"])
    subprocess.run([
        "uv", "pip", "install", "--python", str(env / "bin/python"),
        "--target", str(env / "build-check"), "--", *requirements,
    ], check=True)
PYTHON
if [[ ${1:-verify} == verify ]]; then
    uv pip check --python "$UV_PROJECT_ENVIRONMENT/bin/python"
    echo "Offline dependency check passed"
fi
