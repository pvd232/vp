#!/usr/bin/env bash
# Mount only the verified, private clone attached by the launcher; leave CUDA root intact.
set -Eeuo pipefail
trap 'echo "Environment cache setup failed at line $LINENO: $BASH_COMMAND" >&2' ERR
umask 077
mountpoint=/mnt/vp-cache
device=/dev/disk/by-id/google-environment-cache-part1
for _ in {1..20}; do
    [[ -b $device ]] && break
    sleep 1
done
if [[ ! -b $device ]]; then
    echo "Missing environment-cache partition: $device" >&2
    lsblk -o NAME,FSTYPE,SIZE,MOUNTPOINTS >&2
    exit 1
fi
# Filesystem format is a property of the partition, not lsblk's device naming.
[[ $(sudo -n blkid -s TYPE -o value "$device") == ext4 ]]
rootdev=$(findmnt -no SOURCE /)
cache_dev=$(readlink -f "$device")
root_dev=$(readlink -f "$rootdev")
[[ $cache_dev != "$root_dev" ]]
cache_parent=$(lsblk -no PKNAME "$cache_dev" | head -1)
root_parent=$(lsblk -no PKNAME "$root_dev" | head -1)
[[ -n $cache_parent && $cache_parent != "$root_parent" ]]
echo "Environment cache $cache_dev on $cache_parent; boot $root_dev on $root_parent"
sudo -n install -d -m 755 "$mountpoint"
if mountpoint -q "$mountpoint"; then
    echo "Environment cache already mounted" >&2
    exit 1
fi
sudo -n mount -o nosuid,nodev "$device" "$mountpoint"
bash "$(dirname "$0")/project_seed.sh" tools "$mountpoint" "$HOME/.local/bin"
# A compatible disk supplies system tools only. Its Python and Lean seed
# belongs to a different dependency set and must stay out of the search path.
if [[ ${VP_RUNTIME:-} != regional ]]; then
    seed="$mountpoint/opt/vp-seed"
    sudo -n test -f "$seed/project-seed.json"
    sudo -n chmod 711 "$seed"
    uid=$(id -u) gid=$(id -g)
    for name in python cache; do
        sudo -n test -d "$seed/$name"
        sudo -n chown -R "$uid:$gid" "$seed/$name"
    done
    sudo -n install -d -m 700 -o "$uid" -g "$gid" "$seed/environment"
    mkdir -p "$HOME/.local/share/uv" "$HOME/.cache" "$HOME/.local/bin"
    [[ ! -e $HOME/.local/share/uv/python && ! -L $HOME/.local/share/uv/python ]]
    [[ ! -e $HOME/.cache/uv && ! -L $HOME/.cache/uv ]]
    ln -s "$seed/python" "$HOME/.local/share/uv/python"
    ln -s "$seed/cache" "$HOME/.cache/uv"
    # The public tunnel recipe expects this path. It refers only to this private clone.
    [[ ! -e /opt/vp-seed && ! -L /opt/vp-seed ]]
    sudo -n ln -s "$seed" /opt/vp-seed
fi
# Survive a reboot without relying on the launch user's environment.
printf '%s %s ext4 nosuid,nodev,nofail,x-systemd.device-timeout=30s 0 2\n' "$device" "$mountpoint" | sudo -n tee -a /etc/fstab >/dev/null
