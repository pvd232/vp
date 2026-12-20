#!/usr/bin/env bash
# Claim the image's private seed on a new VM. Keep credentials and user paths local.
set -euo pipefail
umask 077
seed=/opt/vp-seed
[[ -d $seed ]] || exit 0
move_seed() {
    local from=$1 to=$2
    [[ ! -e $to && ! -L $to ]]
    mkdir -p "$(dirname "$to")"
    sudo mv -T "$seed/$from" "$to"
    sudo chown -R "$(id -u):$(id -g)" "$to"
}
move_seed python "$HOME/.local/share/uv/python"
move_seed cache "$HOME/.cache/uv"
