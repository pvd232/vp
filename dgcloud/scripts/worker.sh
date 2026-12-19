#!/usr/bin/env bash
# Install a new worker from the bundle streamed over IAP.
set -euo pipefail
umask 077
infra=$PWD
scripts=$infra/dgcloud/scripts
tunnel_pid=
cleanup() {
    if [[ -n $tunnel_pid ]]; then
        kill "$tunnel_pid" 2>/dev/null || true
        wait "$tunnel_pid" 2>/dev/null || true
    fi
    rm -f -- "$infra/source.bundle" "$infra/viper.bundle" "$infra/recovery.tar.gz"
}
trap cleanup EXIT
settings=$1 model=$2 seed=$3
shift 3
project=${1:-}
mkdir -p "$HOME/.local/bin" "$HOME/.config/dgcloud"
printf '%s\n' "$settings" > "$HOME/.config/dgcloud/config.toml"
chmod 700 "$infra/dgcloud/cli.py"
ln -s "$infra/dgcloud/cli.py" "$HOME/.local/bin/vp"
cat >> "$HOME/.bashrc" <<'PATHS'

# VP and project tools for interactive shells and remote editors.
case ":$PATH:" in
    *":$HOME/.local/bin:"*) ;;
    *) export PATH="$HOME/.local/bin:$PATH" ;;
esac
# Share only an explicitly forwarded session with this worker's save timer.
if [[ -S ${SSH_AUTH_SOCK:-} ]]; then
    ln -sfnT -- "$SSH_AUTH_SOCK" "$HOME/tools/dgcloud/save-agent"
fi
PATHS
# SSH commands can skip .bashrc and the user's login PATH.
if ! command -v vp >/dev/null && [[ ! -e /usr/local/bin/vp && ! -L /usr/local/bin/vp ]]; then
    printf '%s\n' '#!/bin/sh' 'exec "$HOME/.local/bin/vp" "$@"' > vp-wrapper
    sudo -n install -m 755 vp-wrapper /usr/local/bin/vp
    rm vp-wrapper
fi
export PATH="$HOME/.local/bin:$PATH"
[[ -z $project || $project =~ ^[a-zA-Z0-9][a-zA-Z0-9_.-]{0,62}$ ]]
printf '%s\n' "$project" > "$infra/launch-project"
if [[ $model == SPOT ]]; then
    # The watcher runs as the login user under the VM's attached identity.
    user=$(id -un)
    [[ $user =~ ^[a-z_][a-z0-9_-]*$ && $HOME == "/home/$user" ]]
    sudo -n tee /etc/systemd/system/dgcloud-preemption.service >/dev/null <<UNIT
[Unit]
Description=dgcloud Spot preemption notice
After=network-online.target
[Service]
User=$user
Environment=HOME=$HOME
Environment=PATH=$HOME/.local/bin:/usr/local/bin:/usr/bin:/bin:/snap/bin
ExecStart=/usr/bin/python3 -IBu $infra/dgcloud/preempt.py $project
Restart=on-failure
RestartSec=3
UMask=0077
[Install]
WantedBy=multi-user.target
UNIT
    sudo -n systemctl daemon-reload
    sudo -n systemctl enable --now --quiet dgcloud-preemption.service
fi
if [[ ${DGCLOUD_CACHE_DISK:-0} == 1 ]]; then
    echo "DGCLOUD_STAGE Mounting reusable environment cache"
    bash "$scripts/claim_cache.sh"
    export DGCLOUD_SEED_DIR=/mnt/dgcloud-cache/opt/allocate-seed
    export UV_CACHE_DIR="$DGCLOUD_SEED_DIR/cache"
    export UV_PROJECT_ENVIRONMENT="$DGCLOUD_SEED_DIR/environment"
    export UV_LINK_MODE=hardlink
elif [[ $seed == 1 ]]; then
    test -d /opt/allocate-seed
    bash "$scripts/claim_image.sh"
fi
# The cache is mounted before the tunnel tools may claim their private seed.
# Tunnel health is independent of checkout, Python, Lean and input restoration.
# Wait for its verified control-plane connection before declaring readiness.
if [[ -n ${DGCLOUD_TUNNEL_RESOURCE:-} ]]; then
    echo "DGCLOUD_STAGE Starting OpenAI tunnel"
    (
        cd "$infra"
        exec flock -w 120 dgcloud /usr/bin/python3 -IB dgcloud/tunnel.py setup \
            "$DGCLOUD_TUNNEL_RESOURCE" "$DGCLOUD_TUNNEL_INSTANCE"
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
packages=()
for command in git curl rsync; do
    command -v "$command" >/dev/null || packages+=("$command")
done
if (( ${#packages[@]} )); then
    sudo -n apt-get -o DPkg::Lock::Timeout=120 update -qq
    sudo -n env DEBIAN_FRONTEND=noninteractive apt-get -o DPkg::Lock::Timeout=120 install -y "${packages[@]}"
fi

workspace="$HOME/projects/$project"
mkdir -p "$HOME/projects"
[[ ! -e $workspace && ! -L $workspace ]]
echo "DGCLOUD_STAGE Checking out project"
git clone --single-branch --branch "$branch" -- "$infra/source.bundle" "$workspace"
cd "$workspace"
if [[ $(git rev-parse HEAD) != "$revision" ]]; then
    echo 'Git checkout differs from the selected launch revision.' >&2
    exit 1
fi
if [[ -n $origin ]]; then git remote set-url origin "$origin"; else git remote remove origin; fi
if [[ -n $user_name ]]; then git config --local user.name "$user_name"; fi
if [[ -n $user_email ]]; then git config --local user.email "$user_email"; fi
if [[ -f $infra/recovery.tar.gz ]]; then
    python3 -IB "$infra/dgcloud/recovery.py" "$infra/recovery.tar.gz" "$revision"
fi
if [[ -n $bucket ]]; then
    python3 -IB "$infra/dgcloud/environment.py" --bind "$bucket"
    printf '%s\n' "$bucket" > "$infra/launch-bucket"
fi
# The Spot watcher can save the checkout once its original base is recorded.
printf '%s\n' "$branch" > "$infra/launch-branch"
printf '%s\n' "$revision" > "$infra/launch-revision"
if [[ -f $infra/viper.bundle ]]; then
    sibling="$HOME/projects/viper"
    [[ ! -e $sibling && ! -L $sibling ]]
    git clone --quiet --single-branch --branch dgcloud-viper -- "$infra/viper.bundle" "$sibling"
    [[ $(git -C "$sibling" rev-parse HEAD) == "${10}" ]]
    git -C "$sibling" remote set-url origin "$9"
    git -C "$sibling" config remote.origin.fetch '+refs/heads/*:refs/remotes/origin/*'
    git -C "$sibling" branch --unset-upstream
    printf 'VIPER %s installed at %s\n' "${10}" "$sibling"
fi
if [[ ${DGCLOUD_REQUIRE_OFFLINE:-0} == 1 ]]; then
    sudo -n test -f "${DGCLOUD_SEED_DIR:-/opt/allocate-seed}/project-seed.json" || { echo "Missing exact project image seed" >&2; exit 1; }
fi
if [[ -f uv.lock && -f pyproject.toml ]]; then
    if ! command -v uv >/dev/null; then
        bash "$scripts/install_uv.sh" "$HOME/.local/bin/uv"
    fi
    if [[ ${DGCLOUD_CACHE_DISK:-0} == 1 ]]; then
        [[ ! -e .venv && ! -L .venv ]]
        ln -s "$UV_PROJECT_ENVIRONMENT" .venv
    fi
    echo "DGCLOUD_STAGE Installing Python dependencies"
    bash "$scripts/sync_environment.sh" "$match" uv sync --locked
else
    python3 -IB "$infra/dgcloud/environment.py"
fi
python3 -IBu "$infra/dgcloud/provision.py" "$revision" "$bucket"
fi

if [[ -n $bucket ]]; then
    echo "DGCLOUD_STAGE Starting automatic saves"
    user=$(id -un)
    [[ $user =~ ^[a-z_][a-z0-9_-]*$ ]]
    sudo -n tee /etc/systemd/system/dgcloud-autosave.service >/dev/null <<UNIT
[Unit]
Description=dgcloud lease saves
Wants=network-online.target
After=network-online.target
[Service]
User=$user
WorkingDirectory=~
Environment=PATH=/home/$user/.local/bin:/usr/local/bin:/usr/bin:/bin:/snap/bin
ExecStart=/usr/bin/python3 -IBu tools/dgcloud/dgcloud/autosave.py
Restart=on-failure
RestartSec=15
UMask=0077
[Install]
WantedBy=multi-user.target
UNIT
    sudo -n systemctl daemon-reload
    sudo -n systemctl enable --now --quiet dgcloud-autosave.service
    echo 'Automatic saves · every 5 minutes and before expiry'
fi

if [[ -n $tunnel_pid ]]; then
    echo "DGCLOUD_STAGE Waiting for OpenAI tunnel"
    wait "$tunnel_pid"
    tunnel_pid=
fi
