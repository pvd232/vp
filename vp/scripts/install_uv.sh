#!/usr/bin/env bash
# Use the same verified Linux binary on a clean worker and on an image builder.
set -euo pipefail
destination=${1:?Expected a path for the uv executable}
work=$(mktemp -d)
trap 'rm -rf -- "$work"' EXIT
archive=uv-x86_64-unknown-linux-gnu
sha256=0bfe1e1319fcf977189b2cae1e39de6525f9412714a580b5c6d209d03e7dceab
curl -fLsS --retry 3 -o "$work/uv.tgz" \
    "https://github.com/astral-sh/uv/releases/download/0.13.15/$archive.tar.gz"
(cd "$work" && printf '%s  uv.tgz\n' "$sha256" | sha256sum --check --quiet -)
tar -xzf "$work/uv.tgz" -C "$work" "$archive/uv"
install -D -m 755 "$work/$archive/uv" "$destination"
