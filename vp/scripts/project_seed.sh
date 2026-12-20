#!/usr/bin/env bash
# Keep the source-bound image build separate from the public base recipe.
set -euo pipefail
exec python3 -IB "$(dirname "$0")/seed.py" "$@"
