#!/usr/bin/env bash
# Private extension of the authenticated public image recipe.
set -euo pipefail

case ${1:-verify} in
    prepare)
        # Extend only the target chroot install, before apt cleans its lists.
        # Reject an unfamiliar recipe instead of silently omitting a tool.
        packages='apt-get -qq install -y --no-install-recommends git curl ca-certificates python3 zstd'
        grep -Fxq "$packages" build_image.sh
        sed "s/^$packages\$/$packages rsync/" build_image.sh > project_build.sh
        mv project_build.sh build_image.sh
        exit ;;
    tools)
        # The cache is a complete Ubuntu root. Keep its libraries local to
        # these commands so the native CUDA runtime keeps its own loader.
        root=${2%/}
        bin=$3
        lib="$root/usr/lib/x86_64-linux-gnu"
        mkdir -p "$bin"
        for tool in git curl rsync zstd; do
            test -x "$root/usr/bin/$tool"
            [[ ! -e $bin/$tool && ! -L $bin/$tool ]]
            (
                echo '#!/bin/sh'
                if [[ $tool == git ]]; then
                    # Git spawns helpers (including remote-https) by name.
                    echo "export GIT_EXEC_PATH='$root/usr/lib/git-core'"
                    echo "export GIT_TEMPLATE_DIR='$root/usr/share/git-core/templates'"
                    echo "export LD_LIBRARY_PATH='$lib'"
                fi
                echo "exec '$lib/ld-linux-x86-64.so.2' --library-path '$lib' '$root/usr/bin/$tool' \"\$@\""
            ) > "$bin/$tool"
            chmod 755 "$bin/$tool"
        done
        install -m 755 "$root/usr/local/bin/uv" "$bin/uv"
        for tool in git curl rsync zstd uv; do
            "$bin/$tool" --version >/dev/null
        done
        test -x "$("$bin/git" --exec-path)/git-remote-https"
        exit ;;
    seed)
        # Exercise the GPU tool path on the builder before publishing the disk.
        bin=$(mktemp -d)
        trap 'rm -rf -- "$bin"' EXIT
        bash "$0" tools "${2%/opt/vp-seed}" "$bin"
        rm -rf -- "$bin"
        trap - EXIT ;;
    verify)
        for tool in git curl rsync zstd uv; do "$tool" --version >/dev/null; done
        export UV_OFFLINE=1 ;;
esac
exec python3 -IB "$(dirname "$0")/seed.py" "$@"
