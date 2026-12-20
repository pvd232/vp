#!/usr/bin/env bash
# The Debian builder boots on its own disk. Only the never-booted Ubuntu
# partition is published, with no user account, repository or credentials.
set -euo pipefail
umask 022
dev=/dev/disk/by-id/google-image-target-part1
root=/mnt/cloud-image
[[ -b $dev && $(lsblk -no FSTYPE "$dev") == ext4 ]]
[[ $(lsblk -no PKNAME "$dev") != "$(lsblk -no PKNAME "$(findmnt -no SOURCE /)")" ]]
# Expand the unbooted image partition before populating it.
sudo apt-get -qq update
sudo env DEBIAN_FRONTEND=noninteractive apt-get -qq install -y cloud-guest-utils curl ca-certificates python3
disk=$(readlink -f /dev/disk/by-id/google-image-target)
[[ $disk == "/dev/$(lsblk -no PKNAME "$dev")" ]]
sudo growpart "$disk" 1 || [[ $? == 1 ]]
sudo udevadm settle
[[ $(lsblk -bnro SIZE "$dev") -gt 16000000000 ]]
sudo mkdir "$root"
sudo e2fsck -pf "$dev" || [[ $? == 1 ]]
sudo resize2fs "$dev"
sudo mount "$dev" "$root"
trap 'sudo umount -R "$root"' EXIT
grep -q '^VERSION_ID="24.04"$' "$root/etc/os-release"

# Install OS dependencies without starting services in the target.
sudo mount --bind /dev "$root/dev"
sudo mount -t proc proc "$root/proc"
sudo mv "$root/etc/resolv.conf" "$root/etc/resolv.conf.orig"
sudo cp -L /etc/resolv.conf "$root/etc/resolv.conf"
sudo chroot "$root" /usr/bin/env DEBIAN_FRONTEND=noninteractive bash -se <<'APT'
apt-get -qq update
apt-get -qq install -y --no-install-recommends git curl ca-certificates python3 zstd
apt-get clean
rm -rf /var/lib/apt/lists/*
APT
sudo mv -fT "$root/etc/resolv.conf.orig" "$root/etc/resolv.conf"
sudo umount "$root/proc" "$root/dev"

# Seed the package cache from the committed manifests.
seed="$root/opt/vp-seed"
sudo install -d -m 700 -o "$(id -u)" -g "$(id -g)" "$seed"
bash install_uv.sh "$PWD/uv"
sudo install -m 755 uv "$root/usr/local/bin/uv"

bash check_image.sh seed "$seed"
rm -rf "$seed/check"
sudo chown -R root:root "$seed"
sudo sync -f "$root"
sudo umount "$root"
trap - EXIT
echo "Image disk ready"
