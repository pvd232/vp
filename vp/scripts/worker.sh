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
    rm -f -- "$infra/source.bundle" "$infra/viper.bundle"
}
trap cleanup EXIT
settings=$1 model=$2
shift 2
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
    printf '%s\n' '#!/bin/sh' 'export PATH="$HOME/.local/bin:$PATH:/snap/bin"; exec "$HOME/.local/bin/vp" "$@"' > vp-wrapper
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
if [[ -n $project ]]; then
    [[ -f runtime.json && -z ${VP_TUNNEL_RESOURCE:-} ]]
    [[ ! -e source.bundle && ! -e viper.bundle ]]
    touch private-project
    export UV_OFFLINE=1 UV_PYTHON_DOWNLOADS=never
fi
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

branch=$2 revision=$3 origin=$4 user_name=$5 user_email=$6 bucket=$7
echo "VP_STAGE Verifying regional runtime"
/usr/bin/python3 -IB "$scripts/cache_install.py" stage "$infra/runtime.json"
hash -r
for tool in git rsync curl zstd uv; do "$tool" --version >/dev/null; done
[[ -f source.bundle ]]
if [[ -n ${9:-} ]]; then
    [[ -f viper.bundle ]] || { echo "Missing pinned VIPER bundle" >&2; exit 1; }
else
    [[ ! -e viper.bundle ]] || { echo "Unexpected VIPER bundle" >&2; exit 1; }
fi

workspace="$HOME/projects/$project"
mkdir -p "$HOME/projects"
[[ ! -e $workspace && ! -L $workspace ]]
echo "VP_STAGE Checking out project"
git init -q --initial-branch="$branch" "$workspace"
git -C "$workspace" remote add -t "$branch" origin "$origin"
# A cached commit may be shared by several launch branches.
git -C "$workspace" fetch -q --no-tags "$infra/source.bundle" "refs/heads/vp-source:refs/remotes/origin/$branch"
git -C "$workspace" checkout -q -B "$branch" --track "origin/$branch"
cd "$workspace"
if [[ $(git rev-parse HEAD) != "$revision" ]]; then
    echo 'Git checkout differs from the selected launch revision.' >&2
    exit 1
fi
if [[ -n $user_name ]]; then git config --local user.name "$user_name"; fi
if [[ -n $user_email ]]; then git config --local user.email "$user_email"; fi
if [[ -f $infra/viper.bundle ]]; then
    sibling="$HOME/projects/viper"
    [[ ! -e $sibling && ! -L $sibling ]]
    git clone --quiet --single-branch --branch vp-viper -- "$infra/viper.bundle" "$sibling"
    [[ $(git -C "$sibling" rev-parse HEAD) == "$9" ]]
    git -C "$sibling" remote set-url origin "$8"
    git -C "$sibling" config remote.origin.fetch '+refs/heads/*:refs/remotes/origin/*'
    git -C "$sibling" branch --unset-upstream
    printf 'VIPER %s installed at %s\n' "$9" "$sibling"
fi
if [[ -n $bucket ]]; then
    printf '%s\n' "$bucket" > "$infra/launch-bucket"
fi
echo "VP_STAGE Verifying offline dependencies"
/usr/bin/python3 -IB "$scripts/cache_install.py" verify "$infra/runtime.json"
if [[ -f $infra/recovery.json ]]; then
    /usr/bin/python3 -IB "$scripts/cache_install.py" restore "$infra/runtime.json"
fi
if [[ -n $bucket ]]; then
    python3 -IB "$infra/vp/environment.py" --bind "${VP_STAGE_BUCKET:-$bucket}"
fi
# The Spot watcher can save the checkout once its original base is recorded.
printf '%s\n' "$branch" > "$infra/launch-branch"
printf '%s\n' "$revision" > "$infra/launch-revision"
python3 -IBu "$infra/vp/provision.py" "$revision" "$bucket"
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
