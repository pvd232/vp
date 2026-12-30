#!/usr/bin/env bash
# Mount one surviving workspace. Never format or repair a disk on the CPU.
set -euo pipefail
umask 077
device=/dev/disk/by-id/google-vp-workspace
projects="${HOME:-/root}/projects"

workspace_uuid() {
    local key=${VIPER_STAGING_BUCKET#vp-stage-}
    [[ $key =~ ^[0-9a-f]{32}$ ]]
    printf '%s-%s-%s-%s-%s\n' "${key:0:8}" "${key:8:4}" "${key:12:4}" "${key:16:4}" "${key:20}"
}

# Only the two Lean cache binds installed by seed.claim may be removed.
# Validate the full mount tree first. Never force or lazily detach a busy bind.
detach_lean_cache() {
    local tree project cache target dev root extra
    local seen=" "
    local -a binds=()
    tree=$(findmnt -rnR -M "$projects" -o TARGET,MAJ:MIN,FSROOT) || return 1
    [[ ${tree%% *} == "$projects" ]] || return 1
    [[ $tree == *$'\n'* ]] || return 0
    read -r project < "$HOME/tools/vp/launch-project" || return 1
    [[ $project =~ ^[a-zA-Z0-9][a-zA-Z0-9_.-]{0,62}$ ]] || return 1
    cache=$(lsblk -dnro MAJ:MIN /dev/disk/by-id/google-environment-cache-part1) || return 1
    [[ $cache =~ ^[0-9]+:[0-9]+$ ]] || return 1
    [[ $(findmnt -rn -M /mnt/vp-cache -o MAJ:MIN,FSROOT) == "$cache /" ]] || return 1
    while read -r target dev root extra; do
        [[ -z $extra && $dev == "$cache" && $(realpath -e "$target") == "$target" ]] || return 1
        if [[ $target == "$projects/$project/lean/.lake" ]]; then
            [[ $root == /opt/vp-seed/project-lake ]] || return 1
        elif [[ $target == "$projects/viper/lean/.lake" ]]; then
            [[ $root == /opt/vp-seed/viper-lake ]] || return 1
        else
            echo "Unexpected workspace mount: $target" >&2
            return 1
        fi
        [[ $seen != *" $target "* ]] || return 1
        seen+="$target "
        binds+=("$target")
    done <<< "${tree#*$'\n'}"
    for target in "${binds[@]}"; do
        sudo -n umount -- "$target" || return 1
    done
    [[ $(findmnt -rnR -M "$projects" -o TARGET) == "$projects" ]] || return 1
}

case ${1:-} in
mount)
    for _ in {1..30}; do [[ -b $device ]] && break; sleep 1; done
    user=$(id -un)
    [[ $user =~ ^[a-z_][a-z0-9_-]*$ && $HOME == /home/"$user" && -b $device ]]
    [[ ! -L $projects && ! -e $projects ]]
    [[ $(lsblk -dnro TYPE "$device") == disk ]]
    [[ $(lsblk -nro NAME "$device" | wc -l) == 1 ]]
    signatures=$(sudo -n wipefs --noheadings --output TYPE "$device")
    [[ -z $signatures ]]
    uuid=$(workspace_uuid)
    mkdir "$projects"
    sudo -n mkfs.ext4 -q -U "$uuid" "$device"
    sudo -n mount -o nosuid,nodev "$device" "$projects"
    sudo -n chown "$(id -u):$(id -g)" "$projects"
    chmod 700 "$projects"
    printf '%s\n' "$user" > "$projects/.vp-user"
    printf 'UUID=%s %s ext4 nosuid,nodev 0 2\n' "$uuid" "$projects" | sudo -n tee -a /etc/fstab >/dev/null
    ;;
prepare)
    workspace=$2
    [[ $(dirname "$workspace") == "$projects" && ! -L $workspace ]]
    [[ $(realpath "$(findmnt -nro SOURCE -M "$projects")") == "$(realpath "$device")" ]]
    [[ $(sudo -n blkid -s UUID -o value "$device") == "$(workspace_uuid)" ]]
    "$workspace/.venv/bin/python" -Ic 'import inspect; from viper import api; inspect.signature(api.save).parameters["handoff"]'
    sync -f "$projects"
    ;;
seal)
    shift
    [[ $(realpath "$(findmnt -nro SOURCE -M "$projects")") == "$(realpath "$device")" ]]
    [[ $(sudo -n blkid -s UUID -o value "$device") == "$(workspace_uuid)" ]]
    detach_lean_cache || {
        echo "Cannot detach Lean cache safely. Check workspace mounts and stop busy users." >&2
        exit 1
    }
    # Save through a private writable clone. The public remount rejects busy
    # writers and prevents new opens for writing, including during detach.
    exec sudo -n unshare --mount --propagation private bash -ec '
        home=$1
        projects=$home/projects
        mount -o remount,bind,rw "$projects"
        nsenter --mount=/proc/1/ns/mnt mount -o remount,bind,ro "$projects"
        uid=$2 gid=$3 user=$4
        shift 4
        exec setpriv --reuid="$uid" --regid="$gid" --init-groups env HOME="$home" USER="$user" "$@"
    ' vp "$HOME" "$(id -u)" "$(id -g)" "$(id -un)" \
        "PATH=$PATH" "SSH_AUTH_SOCK=${SSH_AUTH_SOCK:-}" VP_HANDOFF=1 \
        "VIPER_STAGING_BUCKET=$VIPER_STAGING_BUCKET" "VIPER_HF_REPOSITORY=$VIPER_HF_REPOSITORY" "$@"
    ;;
unmount)
    # An acknowledged admission may be replayed after a lost SSH response.
    [[ -b $device ]]
    if mountpoint -q "$projects"; then
        [[ $(realpath "$(findmnt -nro SOURCE -M "$projects")") == "$(realpath "$device")" ]]
        sync -f "$projects"
        sudo -n umount "$projects"
    fi
    # A drainer or another mount namespace may still hold the filesystem.
    sudo -n /usr/bin/python3 -I -c 'import os,sys; os.close(os.open(sys.argv[1],os.O_RDONLY|os.O_EXCL))' "$device"
    ;;
*) exit 2 ;;
esac
