#!/usr/bin/env bash
# Keep the Python cache and its verification identical across both recipes.
set -euo pipefail
bash check_python.sh "$@"
if [[ ${1:-verify} == seed ]]; then
    "$2/check/bin/python" -IB tunnel_tools.py install "$2/tunnel"
else
    "$PWD/.venv/bin/python" -IB tunnel_tools.py claim "$PWD/tunnel"
fi
