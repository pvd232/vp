#!/usr/bin/env bash
# Install a pinned checkout and the worker tools streamed over IAP.
set -euo pipefail
umask 077
infra=$PWD
scripts=$infra/vp/scripts
tunnel_pid=
cleanup() {
    if [[ -n $tunnel_pid ]]; then
        kill "$tunnel_pid" 2>/dev/null || true
        wait "$tunnel_pid" 2>/dev/null || true
    fi
    rm -f -- "$infra/source.bundle" "$infra/viper.bundle" "$infra/recovery.tar.gz"
    rm -f -- "$infra/source.bundle.zst" "$infra/viper.bundle.zst" "$infra/source.url"
}
trap cleanup EXIT
settings=$1 model=$2 seed=$3
shift 3
project=${1:-}
if [[ -n ${VP_STAGE_BUCKET:-} ]]; then
    echo "VP_STAGE Checking GPU permissions"
    /usr/bin/python3 -I "$infra/vp/worker_access.py" "${VP_STAGE_CPU:?}" "${VP_STAGE_SECRET:?}"
    unset VP_STAGE_CPU VP_STAGE_SECRET
fi
mkdir -p "$HOME/.local/bin" "$HOME/.config/vp"
printf '%s\n' "$settings" > "$HOME/.config/vp/config.toml"
chmod 700 "$infra/vp/cli.py"
ln -s "$infra/vp/cli.py" "$HOME/.local/bin/vp"
cat >> "$HOME/.bashrc" <<'PATHS'

# VP and project tools for interactive shells and remote editors.
case ":$PATH:" in
    *":$HOME/.local/bin:"*) ;;
    *) export PATH="$HOME/.local/bin:$PATH" ;;
esac
# Share only an explicitly forwarded session with this worker's save timer.
if [[ ! -e $HOME/tools/vp/private-project && -S ${SSH_AUTH_SOCK:-} ]]; then
    ln -sfnT -- "$SSH_AUTH_SOCK" "$HOME/tools/vp/save-agent"
fi
PATHS
# SSH commands can skip .bashrc and the user's login PATH.
if ! command -v vp >/dev/null && [[ ! -e /usr/local/bin/vp && ! -L /usr/local/bin/vp ]]; then
    # shellcheck disable=SC2016 # Expand HOME and arguments when the wrapper runs.
    printf '%s\n' '#!/bin/sh' 'exec "$HOME/.local/bin/vp" "$@"' > vp-wrapper
    sudo -n install -m 755 vp-wrapper /usr/local/bin/vp
    rm vp-wrapper
fi
export PATH="$HOME/.local/bin:$PATH"
[[ -z $project || $project =~ ^[a-zA-Z0-9][a-zA-Z0-9_.-]{0,62}$ ]]
printf '%s\n' "$project" > "$infra/launch-project"
if [[ -n ${VP_STAGE_BUCKET:-} ]]; then
    [[ -n $project && -n ${VP_STAGE_REPOSITORY:-} ]]
    [[ $VP_STAGE_BUCKET =~ ^vp-stage-[a-f0-9]{32}$ ]]
    export VIPER_STAGING_BUCKET="$VP_STAGE_BUCKET"
    printf 'export VIPER_STAGING_BUCKET=%s\n' "$VIPER_STAGING_BUCKET" >> "$HOME/.bashrc"
    printf 'VIPER_STAGING_BUCKET=%s\n' "$VIPER_STAGING_BUCKET" | sudo -n tee -a /etc/environment >/dev/null
    bash "$scripts/regional.sh" mount
    printf '%s\n' "$VP_STAGE_BUCKET" "$VP_STAGE_REPOSITORY" > "$infra/launch-stage"
    if [[ ${VP_STAGE_SUBMITTED:-0} == 1 ]]; then
        printf '%s\n' "$VP_STAGE_BUCKET" > "$infra/launch-submitted"
    fi
fi
if [[ $model == SPOT ]]; then
    # The watcher runs as the login user under the VM's attached identity.
    user=$(id -un)
    [[ $user =~ ^[a-z_][a-z0-9_-]*$ && $HOME == "/home/$user" ]]
    sudo -n tee /etc/systemd/system/vp-preemption.service >/dev/null <<UNIT
[Unit]
Description=vp Spot preemption notice
After=network-online.target
[Service]
User=$user
Environment=HOME=$HOME
Environment=PATH=$HOME/.local/bin:/usr/local/bin:/usr/bin:/bin:/snap/bin
${VP_STAGE_BUCKET:+Environment=VIPER_STAGING_BUCKET=$VP_STAGE_BUCKET}
ExecStart=/usr/bin/python3 -IBu $infra/vp/preempt.py $project
Restart=on-failure
RestartSec=3
UMask=0077
[Install]
WantedBy=multi-user.target
UNIT
    sudo -n systemctl daemon-reload
    sudo -n systemctl enable --now --quiet vp-preemption.service
fi
if [[ -n ${VP_RUNTIME:-} ]]; then
    [[ $VP_RUNTIME == exact || $VP_RUNTIME == regional ]]
    [[ -f runtime.json && -n $project && ${VP_REQUIRE_OFFLINE:-0} == 1 ]]
    [[ -z ${VP_TUNNEL_RESOURCE:-} && ! -e source.json && ! -e source.url ]]
    [[ ! -e source.bundle && ! -e viper.bundle && ! -e recovery.tar.gz ]]
    touch private-project
fi
if [[ ${VP_CACHE_DISK:-0} == 1 ]]; then
    echo "VP_STAGE Mounting reusable environment cache"
    bash "$scripts/claim_cache.sh"
    if [[ ${VP_RUNTIME:-} != regional ]]; then
        export VP_SEED_DIR=/mnt/vp-cache/opt/vp-seed
        export UV_CACHE_DIR="$VP_SEED_DIR/cache"
        export UV_PROJECT_ENVIRONMENT="$VP_SEED_DIR/environment"
        export UV_LINK_MODE=hardlink
    fi
elif [[ $seed == 1 && ${VP_RUNTIME:-} != regional ]]; then
    test -d /opt/vp-seed
    bash "$scripts/claim_image.sh"
fi
if [[ ${VP_REQUIRE_OFFLINE:-0} == 1 ]]; then
    hash -r
    export UV_OFFLINE=1 UV_PYTHON_DOWNLOADS=never
    for tool in git rsync curl zstd uv; do "$tool" --version >/dev/null; done
fi
# The cache is mounted before the tunnel tools may claim their private seed.
# Tunnel health is independent of checkout, Python, Lean and input restoration.
# Wait for its verified control-plane connection before declaring readiness.
if [[ -n ${VP_TUNNEL_RESOURCE:-} ]]; then
    echo "VP_STAGE Starting OpenAI tunnel"
    (
        cd "$infra"
        exec flock -w 120 vp /usr/bin/python3 -IB vp/tunnel.py setup \
            "$VP_TUNNEL_RESOURCE" "$VP_TUNNEL_INSTANCE"
    ) &
    tunnel_pid=$!
fi
if [[ -z $project ]]; then
    bucket=${2:-}
    if [[ -n $bucket ]]; then
        printf '%s\n' "$bucket" > "$infra/launch-bucket"
        echo 'Automatic saves will use the single Git checkout in ~/projects'
    fi
else

branch=$2 revision=$3 origin=$4 user_name=$5 user_email=$6 match=$7 bucket=$8
if [[ -n ${VP_RUNTIME:-} ]]; then
    echo "VP_STAGE Verifying regional runtime"
    /usr/bin/python3 -IB "$scripts/cache_install.py" stage "$infra/runtime.json"
    [[ -f source.bundle ]]
    if [[ -n ${10:-} ]]; then
        [[ -f viper.bundle ]] || { echo "Missing pinned VIPER bundle" >&2; exit 1; }
    else
        [[ ! -e viper.bundle ]] || { echo "Unexpected VIPER bundle" >&2; exit 1; }
    fi
fi
packages=()
for command in git curl rsync; do
    command -v "$command" >/dev/null || packages+=("$command")
done
if [[ -f source.bundle.zst || -f viper.bundle.zst ]]; then
    command -v zstd >/dev/null || packages+=(zstd)
fi
if [[ -f source.json ]]; then
    [[ ${VP_REQUIRE_OFFLINE:-0} == 1 && ! -e source.url && ! -e source.bundle ]]
    echo "VP_STAGE Verifying staged project source"
    python3 -IB vp/source_cache.py source.json source.bundle
    touch private-project
fi
if (( ${#packages[@]} )); then
    [[ ${VP_REQUIRE_OFFLINE:-0} != 1 ]] || { echo "Missing offline system tools" >&2; exit 1; }
    sudo -n apt-get -o DPkg::Lock::Timeout=120 update -qq
    sudo -n env DEBIAN_FRONTEND=noninteractive apt-get -o DPkg::Lock::Timeout=120 install -y "${packages[@]}"
fi

workspace="$HOME/projects/$project"
mkdir -p "$HOME/projects"
[[ ! -e $workspace && ! -L $workspace ]]
echo "VP_STAGE Checking out project"
for bundle in source.bundle.zst viper.bundle.zst; do
    if [[ -f $bundle ]]; then zstd -dq --long=28 --rm "$bundle"; fi
done
if [[ -n ${VP_RUNTIME:-} || -f source.url ]]; then
    git init -q --initial-branch="$branch" "$workspace"
    git -C "$workspace" remote add -t "$branch" origin "$origin"
    if [[ -n ${VP_RUNTIME:-} ]]; then
        # A cached commit may be shared by several launch branches.
        git -C "$workspace" fetch -q --no-tags "$infra/source.bundle" "refs/heads/vp-source:refs/remotes/origin/$branch"
    else
        echo "VP_STAGE Fetching pinned GitHub commit"
        python3 -IB "$infra/vp/git_sync.py" "$workspace" "$origin" "$revision" "$branch"
    fi
    git -C "$workspace" checkout -q -B "$branch" --track "origin/$branch"
else
    git clone --single-branch --branch "$branch" -- "$infra/source.bundle" "$workspace"
fi
cd "$workspace"
if [[ $(git rev-parse HEAD) != "$revision" ]]; then
    echo 'Git checkout differs from the selected launch revision.' >&2
    exit 1
fi
if [[ -n $origin ]]; then git remote set-url origin "$origin"; else git remote remove origin; fi
if [[ -n $user_name ]]; then git config --local user.name "$user_name"; fi
if [[ -n $user_email ]]; then git config --local user.email "$user_email"; fi
if [[ -f $infra/recovery.tar.gz ]]; then
    python3 -IB "$infra/vp/recovery.py" "$infra/recovery.tar.gz" "$revision"
fi
if [[ -n $bucket ]]; then
    python3 -IB "$infra/vp/environment.py" --bind "${VP_STAGE_BUCKET:-$bucket}"
    printf '%s\n' "$bucket" > "$infra/launch-bucket"
fi
# The Spot watcher can save the checkout once its original base is recorded.
printf '%s\n' "$branch" > "$infra/launch-branch"
printf '%s\n' "$revision" > "$infra/launch-revision"
if [[ -f $infra/viper.bundle ]]; then
    sibling="$HOME/projects/viper"
    [[ ! -e $sibling && ! -L $sibling ]]
    git clone --quiet --single-branch --branch vp-viper -- "$infra/viper.bundle" "$sibling"
    [[ $(git -C "$sibling" rev-parse HEAD) == "${10}" ]]
    git -C "$sibling" remote set-url origin "$9"
    git -C "$sibling" config remote.origin.fetch '+refs/heads/*:refs/remotes/origin/*'
    git -C "$sibling" branch --unset-upstream
    printf 'VIPER %s installed at %s\n' "${10}" "$sibling"
fi
if [[ ${VP_REQUIRE_OFFLINE:-0} == 1 && ${VP_RUNTIME:-} != regional ]]; then
    sudo -n test -f "${VP_SEED_DIR:-/opt/vp-seed}/project-seed.json" || { echo "Missing exact project image seed" >&2; exit 1; }
fi
if [[ ${VP_RUNTIME:-} == regional ]]; then
    echo "VP_STAGE Verifying offline dependencies"
    /usr/bin/python3 -IB "$scripts/cache_install.py" verify "$infra/runtime.json"
elif [[ -f uv.lock && -f pyproject.toml ]]; then
    if ! command -v uv >/dev/null; then
        bash "$scripts/install_uv.sh" "$HOME/.local/bin/uv"
    fi
    if [[ ${VP_CACHE_DISK:-0} == 1 ]]; then
        [[ ! -e .venv && ! -L .venv ]]
        ln -s "$UV_PROJECT_ENVIRONMENT" .venv
    fi
    echo "VP_STAGE Installing Python dependencies"
    bash "$scripts/sync_environment.sh" "$match" uv sync --locked
else
    python3 -IB "$infra/vp/environment.py"
fi
python3 -IBu "$infra/vp/provision.py" "$revision" "$bucket"
if [[ ${VP_RUNTIME:-} == exact ]]; then
    /usr/bin/python3 -IB "$scripts/cache_install.py" ready "$infra/runtime.json"
fi
if [[ -n ${VP_STAGE_BUCKET:-} ]]; then
    if [[ ${VP_STAGE_SUBMITTED:-0} == 1 ]]; then
        "$workspace/.venv/bin/python" -IBc 'import huggingface_hub, google.cloud.storage' || {
            echo "Submitted VIPER work requires the locked gcs and hf extras" >&2
            exit 1
        }
    fi
    bash "$scripts/regional.sh" prepare "$workspace"
fi
fi

if [[ -n $bucket ]]; then
    echo "VP_STAGE Starting automatic saves"
    user=$(id -un)
    [[ $user =~ ^[a-z_][a-z0-9_-]*$ ]]
    sudo -n tee /etc/systemd/system/vp-autosave.service >/dev/null <<UNIT
[Unit]
Description=vp lease saves
Wants=network-online.target
After=network-online.target
[Service]
User=$user
WorkingDirectory=~
Environment=PATH=/home/$user/.local/bin:/usr/local/bin:/usr/bin:/bin:/snap/bin
${VP_STAGE_BUCKET:+Environment=VIPER_STAGING_BUCKET=$VP_STAGE_BUCKET}
ExecStart=/usr/bin/python3 -IBu tools/vp/vp/autosave.py
Restart=on-failure
RestartSec=15
UMask=0077
[Install]
WantedBy=multi-user.target
UNIT
    sudo -n systemctl daemon-reload
    sudo -n systemctl enable --now --quiet vp-autosave.service
    echo 'Automatic saves · every 5 minutes and before expiry'
fi

if [[ -n $tunnel_pid ]]; then
    echo "VP_STAGE Waiting for OpenAI tunnel"
    wait "$tunnel_pid"
    tunnel_pid=
fi
