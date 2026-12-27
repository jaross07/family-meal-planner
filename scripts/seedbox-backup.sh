#!/usr/bin/env bash
# Nightly backup of the Whatbox seedbox's app settings, run FROM THE VM.
#
# The VM pulls; nothing is installed or stored on the seedbox, and the R2 key
# never leaves the VM. Each run:
#   1. over ssh, makes consistent copies of the apps' SQLite databases into a
#      temporary folder on the seedbox (scripts/seedbox_snapshot_dbs.py);
#   2. rsyncs the paths in infra/seedbox/paths.txt (minus the caches, artwork
#      and logs in exclude.txt) and those database copies into $MIRROR_DIR on
#      the VM, then deletes the temporary folder on the seedbox;
#   3. saves the seedbox crontab and a list of every file under ~/media
#      (size and path), so lost video can be found and downloaded again;
#   4. backs $MIRROR_DIR up to R2 with restic (encrypted, deduplicated, so
#      each night only adds what changed), applies the retention policy, and
#      verifies a sample of the stored data;
#   5. writes $STATUS_DIR/seedbox.json for the series tracker.
#
# Media itself is not copied here. Restore with scripts/seedbox-restore.sh;
# see docs/SEEDBOX_BACKUP.md. Settings come from /etc/default/fmp-seedbox-backup.
set -Eeuo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO_DIR="$(cd "$SCRIPT_DIR/.." && pwd)"

SEEDBOX_HOST="${SEEDBOX_HOST:-luckycap33@ranger.whatbox.ca}"
SEEDBOX_SSH_KEY="${SEEDBOX_SSH_KEY:-$HOME/.ssh/whatbox_backup}"
MIRROR_DIR="${MIRROR_DIR:-$HOME/seedbox-mirror}"
PATHS_FILE="${PATHS_FILE:-$REPO_DIR/infra/seedbox/paths.txt}"
EXCLUDE_FILE="${EXCLUDE_FILE:-$REPO_DIR/infra/seedbox/exclude.txt}"
MEDIA_DIR="${MEDIA_DIR:-media}"                    # relative to the seedbox home
SNAP_DIR="${SNAP_DIR:-.fmp-backup-snapshots}"      # temporary, relative to the seedbox home
# restic talks to R2 with its own S3 client (rclone's restic bridge is
# rejected by R2). scripts/setup-seedbox-backup.sh writes the repository URL
# and the R2 key into this file, copied from the "r2" rclone remote.
RESTIC_ENV_FILE="${RESTIC_ENV_FILE:-$HOME/.config/fmp/seedbox-restic.env}"
if [ -f "$RESTIC_ENV_FILE" ]; then set -a; . "$RESTIC_ENV_FILE"; set +a; fi
export RESTIC_REPOSITORY="${RESTIC_REPOSITORY:?no restic repository: run scripts/setup-seedbox-backup.sh}"
export RESTIC_PASSWORD_FILE="${RESTIC_PASSWORD_FILE:-$HOME/.config/fmp/seedbox-restic.pass}"
RESTIC_HOST="${RESTIC_HOST:-whatbox}"
KEEP_DAILY="${KEEP_DAILY:-14}"
KEEP_WEEKLY="${KEEP_WEEKLY:-8}"
KEEP_MONTHLY="${KEEP_MONTHLY:-6}"
CHECK_SUBSET="${CHECK_SUBSET:-5%}"                 # share of stored data re-read and verified nightly
SEEDBOX_WARN_GB="${SEEDBOX_WARN_GB:-3}"            # warn when the seedbox repo passes this
BUCKET="${BUCKET:-r2:fmp-backups}"                 # whole bucket, shared with the VM backup
BUCKET_WARN_GB="${BUCKET_WARN_GB:-9}"              # R2 free tier is 10 GB
STATUS_DIR="${STATUS_DIR:-$HOME/backups/status}"
OFFSITE_LABEL="${OFFSITE_LABEL:-r2:fmp-backups/seedbox}"  # shown in the status file

log() { echo "[$(date '+%F %T')] $*"; }

export FMP_STARTED_AT FMP_STAMP FMP_ALERTS="" FMP_LOCAL_PATH="$MIRROR_DIR" FMP_LOCAL_BYTES="" \
  FMP_OFFSITE_DEST="$OFFSITE_LABEL" FMP_OFFSITE_STATUS="disabled" FMP_OFFSITE_TOTAL_BYTES="" \
  FMP_OFFSITE_WARN_BYTES="" FMP_OFFSITE_MAX_BYTES="" FMP_OFFSITE_PRUNED="" \
  FMP_SEEDBOX_DATABASES="" FMP_SEEDBOX_MEDIA_FILES="" FMP_SEEDBOX_MEDIA_BYTES="" \
  FMP_SEEDBOX_BUCKET_BYTES="" FMP_SEEDBOX_SNAPSHOT=""
FMP_STARTED_AT="$(date -u +%FT%TZ)"
FMP_STAMP="$(date +%F)"

alert() { log "ALERT: $1"; FMP_ALERTS+="$1"$'\n'; }

write_status() { # status message
  python3 "$SCRIPT_DIR/write_backup_status.py" "$STATUS_DIR" seedbox "$1" "$2" \
    || log "could not write status file in $STATUS_DIR"
}

SSH_OPTS=(-i "$SEEDBOX_SSH_KEY" -o BatchMode=yes -o IdentitiesOnly=yes
          -o ServerAliveInterval=30 -o ConnectTimeout=30)
remote() { ssh "${SSH_OPTS[@]}" "$SEEDBOX_HOST" "$@"; }
RSYNC_SSH="ssh ${SSH_OPTS[*]}"

SNAP_MADE=0
cleanup_remote() {
  if [ "$SNAP_MADE" = 1 ]; then
    remote "rm -rf -- ~/'$SNAP_DIR'" || log "could not remove ~/$SNAP_DIR on the seedbox"
    SNAP_MADE=0
  fi
}

on_error() {
  local rc=$?
  log "SEEDBOX BACKUP FAILED (exit $rc) at line ${BASH_LINENO[0]}"
  cleanup_remote
  [ "$FMP_OFFSITE_STATUS" = copying ] && FMP_OFFSITE_STATUS=failed
  write_status failed "${FAIL_MSG:-Seedbox backup failed (exit $rc at line ${BASH_LINENO[0]}).} See: journalctl -u fmp-seedbox-backup.service"
  exit "$rc"
}
trap on_error ERR

mkdir -p "$MIRROR_DIR"
exec 9>"$MIRROR_DIR/.lock"
if ! flock -n 9; then
  log "another seedbox backup is already running"
  exit 1
fi

mapfile -t WANTED < <(sed -e 's/#.*//' -e 's/[[:space:]]*$//' -e '/^$/d' "$PATHS_FILE")
for p in "${WANTED[@]}"; do
  case "$p" in /*|*..*|*"'"*) FAIL_MSG="Bad path in $PATHS_FILE: $p"; false ;; esac
done

# Fail early, before touching the seedbox, if R2 or the repository is not reachable.
FAIL_MSG="Could not open the restic repository in $OFFSITE_LABEL. Was scripts/setup-seedbox-backup.sh run?"
restic cat config >/dev/null
restic unlock   # only clears locks left by a run that was killed; they would fail the cleanup and check below

# 1. Database snapshots on the seedbox. ssh exits 255 when it cannot connect;
#    the script exits 1 when some database could not be copied.
log "snapshotting databases on $SEEDBOX_HOST"
FAIL_MSG="Could not reach the seedbox over ssh."
SNAP_MADE=1
# (The "&& rc=0 || rc=$?" form keeps the ERR trap from firing here.)
SNAP_OUT="$(remote "rm -rf -- ~/'$SNAP_DIR' && python3 - '$SNAP_DIR' $(printf "'%s' " "${WANTED[@]}")" \
            < "$SCRIPT_DIR/seedbox_snapshot_dbs.py")" && rc=0 || rc=$?
[ "$rc" = 255 ] && false
printf '%s\n' "$SNAP_OUT" | grep -v '^path ' | sed 's/^/  /'
if [ "$rc" != 0 ]; then
  while read -r line; do alert "Database not backed up tonight (older copies are still in R2): ${line#FAILED }"; done \
    < <(printf '%s\n' "$SNAP_OUT" | grep '^FAILED ' || true)
  printf '%s\n' "$SNAP_OUT" | grep -q '^FAILED ' || { FAIL_MSG="Database snapshot on the seedbox failed (exit $rc)."; false; }
fi
mapfile -t PRESENT < <(printf '%s\n' "$SNAP_OUT" | sed -n 's/^path //p')
FMP_SEEDBOX_DATABASES="$(printf '%s\n' "$SNAP_OUT" | grep -c '^ok ' || true)"
for p in "${WANTED[@]}"; do
  printf '%s\n' "${PRESENT[@]}" | grep -qxF -- "$p" || log "not on the seedbox, skipped: $p"
done
(( ${#PRESENT[@]} > 0 )) || { FAIL_MSG="None of the paths in $PATHS_FILE exist on the seedbox."; false; }

# 2. Copy settings and the database snapshots. rsync exit 24 means files
#    vanished while copying (logs rotating), which is fine.
rsync_pull() { # dest src...
  local dest=$1 rc; shift
  rsync -a --protect-args --delete --delete-excluded --partial-dir=.rsync-partial -e "$RSYNC_SSH" "$@" "$dest" \
    && rc=0 || rc=$?
  [ "$rc" = 0 ] || [ "$rc" = 24 ] || { FAIL_MSG="Copying from the seedbox failed (rsync exit $rc)."; return "$rc"; }
}

log "copying settings"
SRCS=()
for p in "${PRESENT[@]}"; do SRCS+=("$SEEDBOX_HOST:$p"); done
mkdir -p "$MIRROR_DIR/files" "$MIRROR_DIR/databases" "$MIRROR_DIR/extra"
# rsync --delete only reaches the paths it copies, so first drop anything in
# the mirror that is no longer one of them (a path removed from paths.txt).
python3 - "$MIRROR_DIR/files" "${PRESENT[@]}" <<'PY'
import os, shutil, sys
root, keep = sys.argv[1], [p.strip("/") for p in sys.argv[2:]]
def walk(rel):
    for name in os.listdir(os.path.join(root, rel)):
        r = os.path.join(rel, name) if rel else name
        if any(k == r for k in keep):
            continue
        full = os.path.join(root, r)
        if any(k.startswith(r + "/") for k in keep) and os.path.isdir(full) and not os.path.islink(full):
            walk(r)
        else:
            print(f"[mirror] removing {r} (no longer backed up)")
            shutil.rmtree(full) if os.path.isdir(full) and not os.path.islink(full) else os.remove(full)
walk("")
PY
rsync_pull "$MIRROR_DIR/files/" --relative --exclude-from="$EXCLUDE_FILE" "${SRCS[@]}"

log "copying database snapshots"
rsync_pull "$MIRROR_DIR/databases/" --exclude='*.partial' "$SEEDBOX_HOST:$SNAP_DIR/"
cleanup_remote

# 3. Crontab and the media file list.
log "saving crontab and media file list"
remote 'crontab -l' > "$MIRROR_DIR/extra/crontab.txt" 2>/dev/null || echo "# no crontab" > "$MIRROR_DIR/extra/crontab.txt"
if remote "cd ~/'$MEDIA_DIR' && find . -type f -printf '%s\t%p\n'" > "$MIRROR_DIR/extra/media-files.tsv.new"; then
  LC_ALL=C sort -t $'\t' -k2 "$MIRROR_DIR/extra/media-files.tsv.new" > "$MIRROR_DIR/extra/media-files.tsv"
  (( $(wc -l < "$MIRROR_DIR/extra/media-files.tsv") > 0 )) \
    || alert "The media file list is empty; is ~/$MEDIA_DIR on the seedbox still there?"
else
  alert "Could not list ~/$MEDIA_DIR on the seedbox; kept last night's media file list."
  touch "$MIRROR_DIR/extra/media-files.tsv"
fi
rm -f "$MIRROR_DIR/extra/media-files.tsv.new"
FMP_SEEDBOX_MEDIA_FILES="$(wc -l < "$MIRROR_DIR/extra/media-files.tsv")"
FMP_SEEDBOX_MEDIA_BYTES="$(awk -F'\t' '{ s += $1 } END { printf "%d", s }' "$MIRROR_DIR/extra/media-files.tsv")"
# Per top-level folder, for a quick look at what was there.
awk -F'\t' '{ split($2, p, "/"); s[p[2]] += $1; n[p[2]]++ }
            END { for (d in s) printf "%s\t%d files\t%.1f GB\n", d, n[d], s[d] / 1e9 }' \
  "$MIRROR_DIR/extra/media-files.tsv" | sort > "$MIRROR_DIR/extra/media-summary.txt"

FMP_LOCAL_BYTES="$(du -sb --exclude=.lock "$MIRROR_DIR" | cut -f1)"
log "mirror is $(du -sh "$MIRROR_DIR" | cut -f1), $FMP_SEEDBOX_DATABASES databases, $FMP_SEEDBOX_MEDIA_FILES media files listed"

# 4. Off-site with restic.
gb() { awk -v b="$1" 'BEGIN { printf "%.2f", b / 1e9 }'; }
FMP_OFFSITE_STATUS=copying
FAIL_MSG="restic backup to R2 failed."
log "restic backup to $OFFSITE_LABEL"
restic backup --host "$RESTIC_HOST" --tag nightly --exclude "$MIRROR_DIR/.lock" --exclude "$MIRROR_DIR/.last-restic.json" \
  --json "$MIRROR_DIR" | tail -n 1 > "$MIRROR_DIR/.last-restic.json"
FMP_SEEDBOX_SNAPSHOT="$(python3 -c 'import json,sys; print(json.load(open(sys.argv[1])).get("snapshot_id",""))' "$MIRROR_DIR/.last-restic.json" || true)"
log "snapshot ${FMP_SEEDBOX_SNAPSHOT:0:8} saved"

FAIL_MSG="restic forget/prune failed; tonight's snapshot is saved."
restic forget --host "$RESTIC_HOST" --keep-daily "$KEEP_DAILY" --keep-weekly "$KEEP_WEEKLY" \
  --keep-monthly "$KEEP_MONTHLY" --prune
FAIL_MSG="restic check failed: the R2 copy may be damaged."
restic check --read-data-subset="$CHECK_SUBSET"
FMP_OFFSITE_STATUS=ok

# 5. Sizes.
FAIL_MSG=""
REPO_BYTES="$(restic stats --mode raw-data --json | python3 -c 'import json,sys; print(json.load(sys.stdin)["total_size"])')" || REPO_BYTES=""
FMP_OFFSITE_TOTAL_BYTES="$REPO_BYTES"
FMP_OFFSITE_WARN_BYTES="$(awk -v g="$SEEDBOX_WARN_GB" 'BEGIN { printf "%d", g * 1e9 }')"
if [ -n "$REPO_BYTES" ] && (( REPO_BYTES > FMP_OFFSITE_WARN_BYTES )); then
  alert "Seedbox backups in R2 are $(gb "$REPO_BYTES") GB (warning at ${SEEDBOX_WARN_GB} GB). Check what grew: restic stats latest --mode raw-data"
fi
BUCKET_BYTES="$(rclone size --json "$BUCKET" | python3 -c 'import json,sys; print(json.load(sys.stdin)["bytes"])')" || BUCKET_BYTES=""
FMP_SEEDBOX_BUCKET_BYTES="$BUCKET_BYTES"
if [ -n "$BUCKET_BYTES" ] && (( BUCKET_BYTES > $(awk -v g="$BUCKET_WARN_GB" 'BEGIN { printf "%d", g * 1e9 }') )); then
  alert "The whole R2 bucket is $(gb "$BUCKET_BYTES") GB; the free tier ends at 10 GB (then about \$0.015 per GB a month)."
fi
log "seedbox repo $(gb "${REPO_BYTES:-0}") GB, whole bucket $(gb "${BUCKET_BYTES:-0}") GB"

log "seedbox backup completed"
if [ -n "$FMP_ALERTS" ]; then
  write_status warning "Seedbox backup completed with warnings."
else
  write_status ok "Seedbox backup completed."
fi
