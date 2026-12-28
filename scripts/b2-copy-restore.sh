#!/usr/bin/env bash
# Get backups back out of the second copy in Backblaze B2 (docs/B2_COPY.md).
#
#   b2-copy-restore.sh list                     list what is in B2
#   b2-copy-restore.sh vm [DATE]                put a VM night (default: newest)
#                                               back in $BACKUP_DIR/DATE; then
#                                               scripts/restore.sh DATE loads it
#   b2-copy-restore.sh seedbox [SNAPSHOT] [DIR] restore seedbox settings (default
#                                               newest) to DIR on the VM (default
#                                               ~/seedbox-restore/b2-SNAPSHOT)
#
# Nothing here touches the live apps or the seedbox. Load the settings first
# when running by hand:  set -a; . /etc/default/fmp-b2-copy; set +a
set -euo pipefail

BACKUP_DIR="${BACKUP_DIR:-$HOME/backups}"
MIRROR_DIR="${MIRROR_DIR:-$HOME/seedbox-mirror}"
B2_BUCKET="${B2_BUCKET:-vmConfigsBackup}"
B2_PREFIX="${B2_PREFIX:-restic}"
B2_ENV_FILE="${B2_ENV_FILE:-$HOME/.config/fmp/b2-copy.env}"
if [ -f "$B2_ENV_FILE" ]; then set -a; . "$B2_ENV_FILE"; set +a; fi
export RESTIC_REPOSITORY="${B2_COPY_REPOSITORY:-b2:$B2_BUCKET:$B2_PREFIX}"
export RESTIC_PASSWORD_FILE="${RESTIC_PASSWORD_FILE:-$HOME/.config/fmp/seedbox-restic.pass}"
RESTIC_HOST=fmp

case "${1:-}" in
  list)
    exec restic snapshots --host "$RESTIC_HOST" --group-by tags
    ;;
  vm)
    # The night's date is the last part of the snapshot's path.
    found="$(restic snapshots --host "$RESTIC_HOST" --tag vm --json | python3 -c '
import json, sys
want = sys.argv[1]
snaps = [(s["paths"][0].rsplit("/", 1)[-1], s["time"], s["id"], s["paths"][0]) for s in json.load(sys.stdin)]
snaps = sorted(s for s in snaps if not want or s[0] == want)
if snaps:
    print(snaps[-1][0], snaps[-1][2], snaps[-1][3])
' "${2:-}")"
    [ -n "$found" ] || { echo "No VM backup ${2:-} in B2. See: $0 list"; exit 1; }
    read -r date id path <<<"$found"
    out="$BACKUP_DIR/$date"
    [ ! -e "$out" ] || { echo "$out already exists; move it away first to replace it with the B2 copy."; exit 1; }
    mkdir -p "$BACKUP_DIR"
    trap 'rm -rf "$out.b2-partial" || true' EXIT   # don't leave a failed download behind
    rm -rf "$out.b2-partial"
    restic restore "$id:$path" --target "$out.b2-partial"
    (cd "$out.b2-partial" && sha256sum --quiet -c SHA256SUMS)
    mv "$out.b2-partial" "$out"
    echo "Restored $out from B2; checksums match. Next: scripts/restore.sh --drill $date, or scripts/restore.sh $date"
    ;;
  seedbox)
    snap="${2:-latest}"
    out="${3:-$HOME/seedbox-restore/b2-$snap}"
    mkdir -p "$out"
    restic restore "$snap:$MIRROR_DIR" --host "$RESTIC_HOST" --tag seedbox --target "$out"
    echo "Restored to $out (files/, databases/, extra/). See docs/SEEDBOX_BACKUP.md, \"Restore\", for putting an app back."
    ;;
  *)
    sed -n '2,13p' "$0" | sed 's/^# \{0,1\}//'
    exit 2
    ;;
esac
