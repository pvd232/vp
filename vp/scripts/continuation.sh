#!/usr/bin/env bash
# Mount one surviving workspace. Never format or repair a disk on the CPU.
set -euo pipefail
umask 077
device=/dev/disk/by-id/google-vp-workspace

workspace_uuid() {
    local key=${VIPER_STAGING_BUCKET#vp-stage-}
    [[ $key =~ ^[0-9a-f]{32}$ ]]
    printf '%s-%s-%s-%s-%s\n' "${key:0:8}" "${key:8:4}" "${key:12:4}" "${key:16:4}" "${key:20}"
}

# Startup is root-owned metadata. Read workspace data only as the
# original non-root numeric identity, with no supplementary groups.
[[ $EUID == 0 && $VP_PROJECT =~ ^[a-zA-Z0-9][a-zA-Z0-9_.-]{0,62}$ ]]
[[ $VP_OPERATION =~ ^[0-9a-f]{32}$ ]]
if [[ ${1:-} != private ]]; then
    exec unshare --mount --propagation private bash "$0" private
fi
exec 9>/run/vp-continuation.lock
flock -n 9 || exit 0
# Guest attributes carry bounded status, never payload bytes.
# Startup failure is retryable even if it occurs before Python starts.
result=$(mktemp)
# shellcheck disable=SC2329 # Invoked by the EXIT trap even on startup failures.
finish() {
    local code=$?
    trap - EXIT
    trap - ERR
    set +e
    python3 -I - "$code" "$result" <<'REPORT'
import sys
import urllib.request
from pathlib import Path
body = sys.argv[1] + "\n" + Path(sys.argv[2]).read_text(errors="replace")[-4096:]
request = urllib.request.Request(
    "http://metadata.google.internal/computeMetadata/v1/instance/guest-attributes/vp/exit",
    data=body.encode(), method="PUT", headers={"Metadata-Flavor": "Google"})
urllib.request.urlopen(request, timeout=10).close()
REPORT
    systemctl poweroff --no-block
}
trap 'finish' EXIT
# Mark infrastructure failures separately from Viper's exit code 1.
trap 'echo "CPU setup failed at line $LINENO" >>"$result"; exit 75' ERR
# The image builder can have the same login as the GPU worker. Recreate
# the original path without trusting or changing that user's home.
mount -t tmpfs -o mode=755,nosuid,nodev,noexec tmpfs /home
for _ in {1..30}; do [[ -b $device ]] && break; sleep 1; done
[[ -b $device && $(blkid -s UUID -o value "$device") == "$(workspace_uuid)" ]]
mountpoint=/mnt/vp-workspace
mkdir -p "$mountpoint"
mount -t ext4 -o noexec,nosuid,nodev "$device" "$mountpoint"
[[ -f $mountpoint/.vp-user && ! -L $mountpoint/.vp-user ]]
read -r user < "$mountpoint/.vp-user"
[[ $user =~ ^[a-z_][a-z0-9_-]*$ ]]
uid=$(stat -c %u "$mountpoint")
gid=$(stat -c %g "$mountpoint")
[[ $uid -ge 1000 && $gid -ge 1000 ]]
home=/home/$user
mkdir -m755 "$home"
mkdir -m755 "$home/projects"
mount --bind "$mountpoint" "$home/projects"
root="$home/projects/$VP_PROJECT"
[[ -d $root && ! -L $root ]]
cd /
runtime=/opt/vp-regional/bin/python
[[ -x $runtime && $(stat -Lc %u "$runtime") == 0 ]]
case $(realpath "$runtime") in
    /opt/vp-regional/*|/usr/bin/*|/usr/local/bin/*) ;;
    *) exit 75 ;;
esac
private=$(mktemp -d /run/vp-home.XXXXXXXX)
chown "$uid:$gid" "$private"
run=(setpriv --reuid="$uid" --regid="$gid" --clear-groups --no-new-privs
     env -i GIT_DIR=/dev/null GIT_CONFIG_NOSYSTEM=1 HOME="$private" USER="$user" PATH=/usr/bin:/bin)
"${run[@]}" "$runtime" -I -c '
import pathlib, viper
from viper.execution import _offload_worker
for module in (viper, _offload_worker):
    p = pathlib.Path(module.__file__).resolve(strict=True)
    if not p.is_relative_to("/opt/vp-regional") or p.stat().st_uid:
        raise SystemExit("Untrusted Viper installation")
if not callable(getattr(_offload_worker, "regional_pass", None)):
    raise SystemExit("Missing regional worker")
'
status=0
publisher=("${run[@]}" VIPER_STAGING_BUCKET="$VIPER_STAGING_BUCKET" \
    VIPER_HF_REPOSITORY="$VIPER_HF_REPOSITORY" VIPER_HF_TOKEN_SECRET="$VIPER_HF_TOKEN_SECRET" \
    HF_HUB_DISABLE_XET=1 HF_HUB_DISABLE_TELEMETRY=1 "$runtime" -I)
if [[ ${VP_SUBMITTED:-0} == 1 && -n ${VP_RETRY:-} ]]; then
    [[ $VP_RETRY =~ ^[0-9a-f]{32}$ ]] || exit 75
    "${publisher[@]}" - "$root" "$VP_OPERATION" "$VP_RETRY" <<'RETRY'
import os
import sys
from pathlib import Path

from viper import _offload

root, operation, request = sys.argv[1:]
path = Path(root) / ".viper/publications" / operation / "operation.json"
marker = _offload.publication_member_path(path, "retry-" + request, write=True)
# One manual request can reset failed jobs once, even across CPU replacements.
try:
    with marker.open("xb") as file:
        os.fsync(file.fileno())
except FileExistsError:
    sys.exit(0)
directory = os.open(marker.parent, os.O_DIRECTORY)
try:
    os.fsync(directory)
finally:
    os.close(directory)
if _offload.read_publication_status(path).status == "failed":
    # This isolated process exits immediately. Only the trusted regional
    # runner below may drain the queue, never a worker spawned in the checkout.
    _offload.start_publication_worker = lambda root: None
    _offload.retry_publication(path)
RETRY
fi
"${publisher[@]}" -m viper.execution._offload_worker "$root" --regional "$VP_OPERATION" >"$result" || status=$?
if [[ ${VP_SUBMITTED:-0} == 1 && $status == 0 ]]; then
    # A resumed job can have a saved proof. Read the pinned Hub bytes again
    # with a fresh VIPER client before reporting publication to the launcher.
    "${publisher[@]}" - "$root" "$VP_OPERATION" >"$result" <<'VERIFY'
import hashlib
import json
import os
import sys
from pathlib import Path

from viper import _offload
from viper.cloud import ViperCloud

root = Path(sys.argv[1])
ident = sys.argv[2]
path = root / ".viper/publications" / ident / "operation.json"
operation = _offload.load_operation(path)
if operation.status != "succeeded" or not operation.published or not operation.cleaned:
    raise ValueError("VIPER publication is incomplete")
target, = operation.targets
repository = os.environ["VIPER_HF_REPOSITORY"]
if target.repository.repository != repository or target.repository.repo_type != "dataset":
    raise ValueError("Unexpected publication target")
copies = _offload.completed_copies(path, operation)
if not copies or len(copies) != len(operation.jobs):
    raise ValueError("Missing verified copies")
cloud = ViperCloud.for_target(root, target)
cloud.provider.configure_offload()
proof = hashlib.sha256()
for copy in copies:
    cloud.verify_copy(copy)
    proof.update(f"{copy.published.commit} {copy.expected.revision}\n".encode())

# All per-job proofs remain in the workspace. The digest binds the ordered
# commit/manifest pairs without scaling the guest attribute with job count.
print(json.dumps(dict(operation=ident, repository=repository, copies=len(copies),
                      commit=copies[0].published.commit, manifest=copies[0].expected.revision,
                      proof=proof.hexdigest()), sort_keys=True))
VERIFY
fi
sync -f "$mountpoint"
umount "$home/projects"
umount "$mountpoint"
printf 'Regional worker exited with code %s\n' "$status"
exit "$status"
