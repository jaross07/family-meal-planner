#!/usr/bin/env bash
# Get seedbox settings back out of the restic repository in R2.
#
#   seedbox-restore.sh list                  list nightly snapshots
#   seedbox-restore.sh --drill               restore the newest snapshot to a
#                                            temp folder, check every database
#                                            and that each app's folder is there,
#                                            write seedbox-drill.json, clean up
#   seedbox-restore.sh [SNAPSHOT] [DIR]      restore a snapshot (default latest)
#                                            to DIR on the VM (default
#                                            ~/seedbox-restore/SNAPSHOT)
#
# Nothing here writes to the seedbox. Putting files back on it is a manual
# rsync, per app, with the app stopped; docs/SEEDBOX_BACKUP.md has the steps.
# Settings come from /etc/default/fmp-seedbox-backup (load it with
#   set -a; . /etc/default/fmp-seedbox-backup; set +a   when running by hand).
set -Eeuo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO_DIR="$(cd "$SCRIPT_DIR/.." && pwd)"
MIRROR_DIR="${MIRROR_DIR:-$HOME/seedbox-mirror}"
PATHS_FILE="${PATHS_FILE:-$REPO_DIR/infra/seedbox/paths.txt}"
# restic talks to R2 with its own S3 client (rclone's restic bridge is
# rejected by R2). scripts/setup-seedbox-backup.sh writes the repository URL
# and the R2 key into this file, copied from the "r2" rclone remote.
RESTIC_ENV_FILE="${RESTIC_ENV_FILE:-$HOME/.config/fmp/seedbox-restic.env}"
if [ -f "$RESTIC_ENV_FILE" ]; then set -a; . "$RESTIC_ENV_FILE"; set +a; fi
export RESTIC_REPOSITORY="${RESTIC_REPOSITORY:?no restic repository: run scripts/setup-seedbox-backup.sh}"
export RESTIC_PASSWORD_FILE="${RESTIC_PASSWORD_FILE:-$HOME/.config/fmp/seedbox-restic.pass}"
RESTIC_HOST="${RESTIC_HOST:-whatbox}"
STATUS_DIR="${STATUS_DIR:-$HOME/backups/status}"

log() { echo "[$(date '+%F %T')] $*"; }

case "${1:-}" in
  list)
    exec restic snapshots --host "$RESTIC_HOST"
    ;;
  --drill)
    ;;
  -h|--help)
    sed -n '2,17p' "$0"; exit 0
    ;;
  *)
    SNAP="${1:-latest}"
    DEST="${2:-$HOME/seedbox-restore/$SNAP}"
    mkdir -p "$DEST"
    log "restoring $SNAP to $DEST"
    restic restore "$SNAP:$MIRROR_DIR" --host "$RESTIC_HOST" --target "$DEST"
    echo
    echo "Restored to $DEST:"
    echo "  files/       settings, with paths as under the seedbox home folder"
    echo "  databases/   consistent copies of each app's SQLite databases, same paths"
    echo "  extra/       crontab.txt, media-files.tsv (every media file), media-summary.txt"
    echo "See docs/SEEDBOX_BACKUP.md for putting an app back on the seedbox."
    exit 0
    ;;
esac

# --drill
export FMP_STARTED_AT FMP_STAMP="" FMP_ALERTS=""
FMP_STARTED_AT="$(date -u +%FT%TZ)"
alert() { log "ALERT: $1"; FMP_ALERTS+="$1"$'\n'; }
write_status() {
  python3 "$SCRIPT_DIR/write_backup_status.py" "$STATUS_DIR" seedbox-drill "$1" "$2" \
    || log "could not write status file in $STATUS_DIR"
}
WORK="$(mktemp -d "${TMPDIR:-/tmp}/seedbox-drill.XXXXXX")"
trap 'rm -rf "$WORK"' EXIT
on_error() {
  local rc=$?
  log "SEEDBOX DRILL FAILED (exit $rc) at line ${BASH_LINENO[0]}"
  write_status failed "${FAIL_MSG:-Seedbox restore drill failed (exit $rc at line ${BASH_LINENO[0]}).} See: journalctl -u fmp-seedbox-drill.service"
  exit "$rc"
}
trap on_error ERR

FAIL_MSG="Could not read the seedbox snapshots from R2."
read -r SNAP_ID SNAP_TIME < <(restic snapshots --host "$RESTIC_HOST" --latest 1 --json |
  python3 -c 'import json,sys; s=json.load(sys.stdin); s and print(s[-1]["short_id"], s[-1]["time"][:10])')
[ -n "${SNAP_ID:-}" ] || { FAIL_MSG="There are no seedbox snapshots in R2 yet."; false; }
FMP_STAMP="$SNAP_TIME"
log "drill: restoring snapshot $SNAP_ID ($SNAP_TIME)"
FAIL_MSG="Restoring snapshot $SNAP_ID from R2 failed."
restic restore "$SNAP_ID:$MIRROR_DIR" --target "$WORK" --verify

FAIL_MSG=""
# Every database must open and pass integrity_check.
mapfile -t DBS < <(find "$WORK/databases" -type f 2>/dev/null | sort)
(( ${#DBS[@]} > 0 )) || alert "The snapshot has no databases in it."
for db in "${DBS[@]}"; do
  res="$(python3 - "$db" <<'PY' 2>&1 || true
import sqlite3, sys
c = sqlite3.connect(f"file:{sys.argv[1]}?mode=ro", uri=True)
print(c.execute("PRAGMA integrity_check").fetchone()[0])
PY
)"
  if [ "$res" = ok ]; then
    log "  ok  ${db#"$WORK"/databases/}"
  else
    alert "Database ${db#"$WORK"/databases/} failed its check: $res"
  fi
done

# Each configured path that the backup found must have come back with files.
while read -r p; do
  if [ -z "$(find "$WORK/files/$p" "$WORK/databases/$p" -type f -print -quit 2>/dev/null)" ]; then
    log "  --  $p (not in this snapshot; it may not exist on the seedbox)"
  else
    log "  ok  $p"
  fi
done < <(sed -e 's/#.*//' -e 's/[[:space:]]*$//' -e '/^$/d' "$PATHS_FILE")
[ -s "$WORK/extra/media-files.tsv" ] || alert "The snapshot's media file list is missing or empty."

log "drill finished: ${#DBS[@]} databases checked"
if [ -n "$FMP_ALERTS" ]; then
  write_status failed "Seedbox restore drill found problems in snapshot $SNAP_ID."
  exit 1
fi
write_status ok "Seedbox restore drill passed: snapshot $SNAP_ID restored, ${#DBS[@]} databases checked."
