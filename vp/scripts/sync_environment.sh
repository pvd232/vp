#!/usr/bin/env bash
# Run the project's locked install once with its verified cache policy.
set -euo pipefail
match=$1
shift
export PATH="$HOME/.local/bin:$PATH"
log=$(mktemp)
trap 'rm -f -- "$log"' EXIT
install_locked() {
    if [[ ${VP_VERBOSE:-0} == 1 ]]; then
        "$@" >&2
    else
        "$@" >"$log" 2>&1
    fi
}
case $match in
    exact|compatible|fallback) ;;
    *) echo "Unknown image match: $match" >&2; exit 2 ;;
esac
if [[ ${VP_REQUIRE_OFFLINE:-0} == 1 ]]; then
    [[ $match != fallback ]] || { echo "Offline sync requires a cache" >&2; exit 1; }
    export UV_OFFLINE=1 UV_PYTHON_DOWNLOADS=never
fi
if [[ $match == fallback ]] || ! UV_OFFLINE=1 install_locked "$@"; then
    if [[ ${VP_REQUIRE_OFFLINE:-0} == 1 ]]; then
        cat "$log" >&2
        echo "Verified project image failed offline synchronization" >&2
        exit 1
    fi
    if [[ $match != fallback ]]; then
        echo "Synchronizing missing locked Python packages." >&2
    fi
    bash "$(dirname "$0")/build_tools.sh"
    install_locked "$@" || { status=$?; cat "$log" >&2; exit "$status"; }
fi
python3 -IB "$(dirname "$0")/../environment.py" --python
