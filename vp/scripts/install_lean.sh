#!/usr/bin/env bash
# Use the same toolchain in Lake, new terminals and the editor.
set -euo pipefail
export PATH="$HOME/.elan/bin:$PATH"
if [[ ! -x $HOME/.elan/bin/elan ]]; then
    [[ $(uname -m) == x86_64 ]] || { echo 'Expected an x86_64 worker' >&2; exit 1; }
    tmp=$(mktemp -d)
    trap 'rm -rf -- "$tmp"' EXIT
    cd "$tmp"
    curl -fsSL --retry 3 -o elan.tar.gz \
        https://github.com/leanprover/elan/releases/download/v4.1.2/elan-x86_64-unknown-linux-gnu.tar.gz
    echo 'f81c2e48c1588d4612cd2c8851947898a45ac8d72748a07dff3a5694f1cf589b  elan.tar.gz' | sha256sum -c -
    tar -xzf elan.tar.gz elan-init
    ./elan-init -y --no-modify-path --default-toolchain none
fi
elan toolchain install "$1"
elan default "$1"
