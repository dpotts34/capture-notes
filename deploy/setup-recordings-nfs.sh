#!/bin/sh
set -eu

# Mount an NFS export for the recording archive, as root:
#   RECORDINGS_NFS_SOURCE=nas.example.invalid:/recordings ./setup-recordings-nfs.sh [rollback]
mountpoint="${RECORDINGS_MOUNTPOINT:-/mnt/voice-recordings}"
source="${RECORDINGS_NFS_SOURCE:?set RECORDINGS_NFS_SOURCE to host:/export}"
marker='# voice-note-intake NFS'
entry="$source $mountpoint nfs4 rw,hard,_netdev,nofail,x-systemd.automount,x-systemd.idle-timeout=600 0 0"

if [ "${1:-}" = rollback ]; then
    python3 - "$marker" "$source" <<'PY'
from pathlib import Path
import sys
p = Path('/etc/fstab')
marker, source = sys.argv[1:3]
lines = p.read_text().splitlines()
p.write_text('\n'.join(line for line in lines if line != marker and not line.startswith(source + ' ')) + '\n')
PY
    systemctl daemon-reload
    umount "$mountpoint" 2>/dev/null || true
    rmdir "$mountpoint" 2>/dev/null || true
    exit 0
fi

apt-get update
apt-get install -y nfs-common
install -d -m 0755 "$mountpoint"
cp -a /etc/fstab "/etc/fstab.voice-note-intake.$(date +%Y%m%d%H%M%S).bak"
if ! grep -Fqx "$entry" /etc/fstab; then
    printf '\n%s\n%s\n' "$marker" "$entry" >> /etc/fstab
fi
systemctl daemon-reload
mount "$mountpoint"
findmnt --mountpoint "$mountpoint" -o TARGET,SOURCE,FSTYPE,OPTIONS
