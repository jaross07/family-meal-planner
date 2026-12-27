#!/usr/bin/env bash
# Second off-site copy of the small backups, in Backblaze B2 (docs/B2_COPY.md).
#
# The VM backup (scripts/backup.sh) and the seedbox settings backup
# (scripts/seedbox-backup.sh) both go to Cloudflare R2. This copies the same
# data to B2 as well, from the files on the VM's disk and never from R2, so a
# lost Cloudflare account or a damaged R2 backup can't reach this copy. Each run:
#   1. checks the newest night in $BACKUP_DIR against its SHA256SUMS and backs
#      it up with restic (encrypted, deduplicated), tag "vm";
#   2. backs up the seedbox settings mirror $MIRROR_DIR, tag "seedbox";
#   3. applies the retention policy and verifies a sample of the stored data;
#   4. downloads the VM night back from B2 and checks its SHA256SUMS;
#   5. writes $STATUS_DIR/b2-copy.json for the series tracker.
#
# If one of the two is missing or damaged, the other is still copied and the
# run ends as a warning. Settings come from /etc/default/fmp-b2-copy; set up
# with scripts/setup-b2-copy.sh, restore with scripts/b2-copy-restore.sh.
set -Eeuo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"

BACKUP_DIR="${BACKUP_DIR:-$HOME/backups}"
MIRROR_DIR="${MIRROR_DIR:-$HOME/seedbox-mirror}"
B2_BUCKET="${B2_BUCKET:-vmConfigsBackup}"
B2_PREFIX="${B2_PREFIX:-restic}"
B2_ENV_FILE="${B2_ENV_FILE:-$HOME/.config/fmp/b2-copy.env}"
if [ -f "$B2_ENV_FILE" ]; then set -a; . "$B2_ENV_FILE"; set +a; fi
# Not RESTIC_REPOSITORY from the environment: that name means the R2 repository
# in the seedbox scripts, and this must never write there.
export RESTIC_REPOSITORY="${B2_COPY_REPOSITORY:-b2:$B2_BUCKET:$B2_PREFIX}"
export RESTIC_PASSWORD_FILE="${RESTIC_PASSWORD_FILE:-$HOME/.config/fmp/seedbox-restic.pass}"
RESTIC_HOST=fmp                                    # fixed, so a rebuilt VM carries on the same history
KEEP_DAILY="${KEEP_DAILY:-30}"
KEEP_WEEKLY="${KEEP_WEEKLY:-8}"
KEEP_MONTHLY="${KEEP_MONTHLY:-12}"
CHECK_SUBSET="${CHECK_SUBSET:-5%}"
B2_COPY_WARN_GB="${B2_COPY_WARN_GB:-10}"
LOCK_WAIT="${LOCK_WAIT:-3600}"                     # seconds to wait for a running backup to finish
STATUS_DIR="${STATUS_DIR:-$BACKUP_DIR/status}"

log() { echo "[$(date '+%F %T')] $*"; }
gb() { awk -v b="$1" 'BEGIN { printf "%.2f", b / 1e9 }'; }

export FMP_STARTED_AT FMP_STAMP="" FMP_ALERTS="" FMP_OFFSITE_DEST="b2:$B2_BUCKET/$B2_PREFIX" \
  FMP_OFFSITE_STATUS="disabled" FMP_OFFSITE_TOTAL_BYTES="" FMP_OFFSITE_WARN_BYTES="" \
  FMP_OFFSITE_MAX_BYTES="" FMP_OFFSITE_PRUNED=""
FMP_STARTED_AT="$(date -u +%FT%TZ)"

alert() { log "ALERT: $1"; FMP_ALERTS+="$1"$'\n'; }

write_status() { # status message
  python3 "$SCRIPT_DIR/write_backup_status.py" "$STATUS_DIR" b2-copy "$1" "$2" \
    || log "could not write status file in $STATUS_DIR"
}

WORK=""
trap '[ -z "$WORK" ] || rm -rf "$WORK"' EXIT
on_error() {
  local rc=$?
  log "B2 COPY FAILED (exit $rc) at line ${BASH_LINENO[0]}"
  [ "$FMP_OFFSITE_STATUS" = copying ] && FMP_OFFSITE_STATUS=failed
  write_status failed "${FAIL_MSG:-The second copy to B2 failed (exit $rc at line ${BASH_LINENO[0]}).} See: journalctl -u fmp-b2-backup.service"
  exit "$rc"
}
trap on_error ERR

mkdir -p "$STATUS_DIR"
exec 9>"$STATUS_DIR/.b2-copy.lock"
if ! flock -n 9; then
  log "another copy to B2 is already running"
  exit 1
fi

FAIL_MSG="Could not open the backup repository in B2 bucket $B2_BUCKET. Was scripts/setup-b2-copy.sh run, and is the key still valid?"
restic cat config >/dev/null
restic unlock   # only clears locks left by a run that was killed

FMP_OFFSITE_STATUS=copying
save() { # tag path
  restic backup --host "$RESTIC_HOST" --tag "$1" --exclude "$MIRROR_DIR/.lock" \
    --exclude "$MIRROR_DIR/.last-restic.json" "$2"
}

# 1. The VM's newest night. Holding the backup's own lock keeps it from
#    replacing or pruning the folder meanwhile.
FAIL_MSG="A VM backup was still running after $LOCK_WAIT seconds."
exec 8>"$BACKUP_DIR/.backup.lock"
flock -w "$LOCK_WAIT" 8
VM_DONE=0
FAIL_MSG=""
NIGHT="$(find "$BACKUP_DIR" -mindepth 1 -maxdepth 1 -type d -name '20??-??-??' -printf '%f\n' | sort | tail -n 1)"
if [ -z "$NIGHT" ]; then
  alert "No VM backup found in $BACKUP_DIR, so none was copied to B2."
elif ! (cd "$BACKUP_DIR/$NIGHT" && sha256sum --quiet -c SHA256SUMS); then
  alert "The $NIGHT VM backup on the VM's disk doesn't match its checksums, so it was not copied to B2. Older copies are still there."
else
  FMP_STAMP="$NIGHT"
  FAIL_MSG="Uploading the VM backup to B2 failed."
  log "copying VM backup $NIGHT"
  save vm "$BACKUP_DIR/$NIGHT"
  VM_DONE=1
fi
flock -u 8

# 2. The seedbox settings, as last pulled by scripts/seedbox-backup.sh. They
#    are copied even when that run failed later on (at R2, say): this copy is
#    for exactly that case.
SEEDBOX_DONE=0
if [ -z "$(find "$MIRROR_DIR/files" -type f -print -quit 2>/dev/null)" ] ||
   [ -z "$(find "$MIRROR_DIR/databases" -type f -print -quit 2>/dev/null)" ]; then
  alert "The seedbox settings in $MIRROR_DIR are missing or empty, so they were not copied to B2. Older copies are still there."
else
  FAIL_MSG="A seedbox backup was still running after $LOCK_WAIT seconds."
  exec 7>"$MIRROR_DIR/.lock"
  flock -w "$LOCK_WAIT" 7
  FAIL_MSG="Uploading the seedbox settings to B2 failed."
  log "copying seedbox settings"
  save seedbox "$MIRROR_DIR"
  SEEDBOX_DONE=1
  flock -u 7
fi
FAIL_MSG="There was nothing to copy to B2: no good VM backup and no seedbox settings."
(( VM_DONE + SEEDBOX_DONE > 0 ))

# 3. Retention and check. Grouped by tag: the VM snapshots' paths differ every
#    night, and restic's default grouping by path would keep them all forever.
FAIL_MSG="Tonight's copy is in B2, but removing old snapshots failed."
restic forget --host "$RESTIC_HOST" --group-by host,tags --keep-daily "$KEEP_DAILY" \
  --keep-weekly "$KEEP_WEEKLY" --keep-monthly "$KEEP_MONTHLY" --prune
FAIL_MSG="The check of the B2 copy failed: it may be damaged."
restic check --read-data-subset="$CHECK_SUBSET"

# 4. Bring the VM night back and check it, so a copy that can't be restored shows up.
if [ "$VM_DONE" = 1 ]; then
  FAIL_MSG="Tonight's VM backup could not be restored from B2 correctly."
  WORK="$(mktemp -d "${TMPDIR:-/tmp}/b2-copy.XXXXXX")"
  restic restore "latest:$BACKUP_DIR/$NIGHT" --host "$RESTIC_HOST" --tag vm --target "$WORK"
  (cd "$WORK" && sha256sum --quiet -c SHA256SUMS)
  log "restored $NIGHT from B2; checksums match"
fi
FMP_OFFSITE_STATUS=ok

# 5. Size.
FAIL_MSG=""
REPO_BYTES="$(restic stats --mode raw-data --json | python3 -c 'import json,sys; print(json.load(sys.stdin)["total_size"])')" || REPO_BYTES=""
FMP_OFFSITE_TOTAL_BYTES="$REPO_BYTES"
FMP_OFFSITE_WARN_BYTES="$(awk -v g="$B2_COPY_WARN_GB" 'BEGIN { printf "%d", g * 1e9 }')"
if [ -n "$REPO_BYTES" ] && (( REPO_BYTES > FMP_OFFSITE_WARN_BYTES )); then
  alert "The second copy in B2 is $(gb "$REPO_BYTES") GB (warning at ${B2_COPY_WARN_GB} GB)."
fi
log "B2 repository is $(gb "${REPO_BYTES:-0}") GB"

if [ -n "$FMP_ALERTS" ]; then
  write_status warning "Second copy to B2 completed with warnings."
else
  write_status ok "VM backup and seedbox settings copied to B2; the VM backup was restored and matched."
fi
log "second copy completed"
