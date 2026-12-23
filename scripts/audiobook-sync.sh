#!/usr/bin/env bash
# Nightly backup of the audiobook library on the Whatbox seedbox to Backblaze
# B2, run FROM THE VM (docs/AUDIOBOOK_BACKUP.md).
#
# rclone reads the seedbox over sftp and streams each file, encrypted, to B2:
# nothing is staged on the seedbox or on the VM's disk, and the B2 key never
# leaves the VM. Each run:
#   1. counts the files and bytes in the library on the seedbox, and refuses to
#      go on if the library looks gone or much smaller than last time (so a
#      missing folder can't empty the backup);
#   2. `rclone sync` to the crypt remote: new and changed books are uploaded,
#      books gone from the seedbox are hidden in B2 (the bucket's lifecycle rule
#      keeps hidden versions for 30 days, so they can still be restored), and
#      --max-delete stops a run that would hide more than MAX_DELETE files;
#   3. measures the bucket (hidden versions included) and warns past
#      AUDIOBOOKS_WARN_GB;
#   4. writes $STATUS_DIR/audiobooks.json for the series tracker.
#
# The first copy (about 1.3 TB) takes more than a night: each run stops
# starting new files after MAX_DURATION and the next night carries on.
# Settings come from /etc/default/fmp-audiobook-backup; set up with
# scripts/setup-audiobook-backup.sh. Restore with scripts/audiobook-restore.sh.
set -Eeuo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"

SRC="${SRC:-whatbox-sftp:media/Audiobooks}"
DEST="${DEST:-b2-audiobooks-crypt:}"
BUCKET_REMOTE="${BUCKET_REMOTE:-b2-audiobooks:nobleshrew-audiobooks}"
EXCLUDE_FILE="${EXCLUDE_FILE:-$SCRIPT_DIR/../infra/seedbox/audiobooks-exclude.txt}"
MAX_DELETE="${MAX_DELETE:-50}"            # files one night may hide in B2
MAX_DROP_PCT="${MAX_DROP_PCT:-10}"        # refuse when the library shrank by more than this since the last run
MIN_FILES="${MIN_FILES:-100}"             # refuse when the library has fewer files than this
MAX_DURATION="${MAX_DURATION:-20h}"       # stop starting new uploads after this long
TRANSFERS="${TRANSFERS:-4}"
STALL_MINUTES="${STALL_MINUTES:-45}"     # stop when no bytes moved for this long
# rclone keeps up to TRANSFERS chunks per large file in memory, so the upload
# uses up to TRANSFERS x TRANSFERS x B2_CHUNK_SIZE of RAM (4 x 4 x 32M = 512 MB).
B2_CHUNK_SIZE="${B2_CHUNK_SIZE:-32M}"
BWLIMIT="${BWLIMIT:-}"                    # e.g. 20M (bytes/s); empty = no limit
AUDIOBOOKS_WARN_GB="${AUDIOBOOKS_WARN_GB:-2000}"
STATUS_DIR="${STATUS_DIR:-$HOME/backups/status}"
STATE_DIR="${STATE_DIR:-$HOME/.local/state/fmp-audiobooks}"
FORCE="${FORCE:-0}"                       # 1 = skip the shrink check once (after a deliberate clean-up)

log() { echo "[$(date '+%F %T')] $*"; }
gb() { awk -v b="$1" 'BEGIN { printf "%.1f", b / 1e9 }'; }

export FMP_STARTED_AT FMP_STAMP FMP_ALERTS="" FMP_OFFSITE_DEST="$DEST" FMP_OFFSITE_STATUS="disabled" \
  FMP_OFFSITE_TOTAL_BYTES="" FMP_OFFSITE_WARN_BYTES="" \
  FMP_AUDIOBOOKS_FILES="" FMP_AUDIOBOOKS_BYTES="" FMP_AUDIOBOOKS_COPIED_FILES="" \
  FMP_AUDIOBOOKS_COPIED_BYTES="" FMP_AUDIOBOOKS_DELETED_FILES="" FMP_AUDIOBOOKS_COMPLETE=""
FMP_STARTED_AT="$(date -u +%FT%TZ)"
FMP_STAMP="$(date +%F)"

alert() { log "ALERT: $1"; FMP_ALERTS+="$1"$'\n'; }

write_status() { # status message
  python3 "$SCRIPT_DIR/write_backup_status.py" "$STATUS_DIR" audiobooks "$1" "$2" \
    || log "could not write status file in $STATUS_DIR"
}

on_error() {
  local rc=$?
  log "AUDIOBOOK BACKUP FAILED (exit $rc) at line ${BASH_LINENO[0]}"
  [ "$FMP_OFFSITE_STATUS" = copying ] && FMP_OFFSITE_STATUS=failed
  write_status failed "${FAIL_MSG:-Audiobook backup failed (exit $rc at line ${BASH_LINENO[0]}).} See: journalctl -u fmp-audiobook-sync.service"
  exit "$rc"
}

main() {
  trap on_error ERR
  mkdir -p "$STATE_DIR"
  exec 9>"$STATE_DIR/.lock"
  if ! flock -n 9; then
    log "another audiobook backup is already running"
    exit 1
  fi
  local filters=()
  [ -f "$EXCLUDE_FILE" ] && filters=(--exclude-from "$EXCLUDE_FILE")

  # 1. What is on the seedbox now. Fail before B2 is touched if it looks wrong.
  log "counting $SRC"
  FAIL_MSG="Could not list the audiobooks on the seedbox ($SRC)."
  local size files bytes
  size="$(rclone size --json "${filters[@]}" "$SRC")"
  files="$(python3 -c 'import json,sys; print(json.load(sys.stdin)["count"])' <<<"$size")"
  bytes="$(python3 -c 'import json,sys; print(json.load(sys.stdin)["bytes"])' <<<"$size")"
  FMP_AUDIOBOOKS_FILES="$files" FMP_AUDIOBOOKS_BYTES="$bytes"
  log "seedbox has $files files, $(gb "$bytes") GB"
  FAIL_MSG="The seedbox library has only $files files (fewer than $MIN_FILES); not syncing, so the backup isn't emptied. Is ~/media/Audiobooks still there?"
  (( files >= MIN_FILES ))
  local last=""
  [ -f "$STATE_DIR/last-files" ] && last="$(cat "$STATE_DIR/last-files")"
  if [[ "$last" =~ ^[0-9]+$ ]] && (( last > 0 )) && [ "$FORCE" != 1 ]; then
    local drop=$(( (last - files) * 100 / last ))
    FAIL_MSG="The seedbox library shrank by $drop% since the last run ($last -> $files files); not syncing. If that was on purpose, run once with FORCE=1 (docs/AUDIOBOOK_BACKUP.md)."
    (( drop <= MAX_DROP_PCT ))
  fi

  # 2. Sync. rclone's JSON log carries the final transfer and delete counts.
  #    Hitting --max-duration is a fatal error to rclone (exit 7, or 10 in
  #    newer versions); here it only means the rest is picked up next night.
  local runlog="$STATE_DIR/last-run.log" rc=0
  local args=(sync "$SRC" "$DEST" "${filters[@]}" --max-delete "$MAX_DELETE"
              --transfers "$TRANSFERS" --b2-chunk-size "$B2_CHUNK_SIZE" --checkers 8 --fast-list --retries 5 --low-level-retries 20
              --max-duration "$MAX_DURATION" --cutoff-mode soft
              --use-json-log --log-level INFO --stats 10m --stats-log-level NOTICE)
  [ -n "$BWLIMIT" ] && args+=(--bwlimit "$BWLIMIT")
  FMP_OFFSITE_STATUS=copying
  log "rclone sync $SRC -> $DEST"
  # rclone keeps retrying when B2 refuses uploads over the account's storage
  # cap, so watch the log and stop it then. The log is also echoed to the journal.
  local pid tailpid capped=0 stalled=0 last_bytes=-1 last_change now_bytes
  last_change=$(date +%s)
  : > "$runlog"
  rclone "${args[@]}" >> "$runlog" 2>&1 9>&- &
  pid=$!
  tail -n +1 -f --pid="$pid" "$runlog" &
  tailpid=$!
  while kill -0 "$pid" 2>/dev/null; do
    if grep -qiE 'cap[ _]exceeded' "$runlog"; then
      capped=1
      log "B2 refused uploads (storage cap exceeded); stopping rclone"
      kill "$pid" 2>/dev/null || true
      break
    fi
    # A transfer can stall with no error (one cover image hung for over an
    # hour on 2026-12-23). rclone logs stats every 10 minutes; when the byte
    # count (and the files checked) haven't moved for STALL_MINUTES, stop and let the next run retry.
    now_bytes="$(grep -o '"stats":{"bytes":[0-9]*,"checks":[0-9]*' "$runlog" | tail -n 1 || true)"
    if [ -n "$now_bytes" ] && [ "$now_bytes" != "$last_bytes" ]; then
      last_bytes="$now_bytes"
      last_change=$(date +%s)
    elif (( $(date +%s) - last_change > STALL_MINUTES * 60 )); then
      stalled=1
      log "no upload progress for $STALL_MINUTES minutes; stopping rclone"
      kill "$pid" 2>/dev/null || true
      break
    fi
    sleep "${CAP_POLL_SECONDS:-30}"
  done
  wait "$pid" && rc=0 || rc=$?
  wait "$tailpid" 2>/dev/null || true
  local stats
  stats="$(python3 - "$runlog" <<'PY'
import json, sys
last = {}
for line in open(sys.argv[1], errors="replace"):
    try:
        d = json.loads(line)
    except ValueError:
        continue
    if isinstance(d, dict) and isinstance(d.get("stats"), dict):
        last = d["stats"]
print(last.get("transfers", 0), last.get("bytes", 0), last.get("deletes", 0), last.get("errors", 0))
PY
)" || stats="0 0 0 0"
  read -r FMP_AUDIOBOOKS_COPIED_FILES FMP_AUDIOBOOKS_COPIED_BYTES FMP_AUDIOBOOKS_DELETED_FILES _ <<<"$stats"
  log "uploaded $FMP_AUDIOBOOKS_COPIED_FILES files ($(gb "$FMP_AUDIOBOOKS_COPIED_BYTES") GB), hid $FMP_AUDIOBOOKS_DELETED_FILES in B2, rclone exit $rc"

  if [ "$capped" = 1 ]; then
    FAIL_MSG="Backblaze refused uploads: the account's storage cap was reached. Raise it in the B2 web page under Caps & Alerts; files uploaded so far are kept and the next run carries on."
    false
  fi
  if [ "$stalled" = 1 ]; then
    rc=10
    alert "Upload stalled (no progress for $STALL_MINUTES minutes) and was stopped; the next run retries the rest."
  fi
  if grep -q 'max-delete threshold' "$runlog"; then
    FAIL_MSG="More than $MAX_DELETE files disappeared from the seedbox since the last run; rclone stopped hiding them in B2 after $MAX_DELETE. If that was on purpose, run once with MAX_DELETE=500 (docs/AUDIOBOOK_BACKUP.md); if not, restore them with scripts/audiobook-restore.sh."
    false
  fi
  if [ "$rc" != 0 ] && grep -q 'max transfer duration reached' "$runlog" \
     && ! grep '"level":"error"' "$runlog" | grep -v 'max transfer duration reached\|Fatal error received\|not deleting' | grep -q .; then
    rc=10
  fi
  case "$rc" in
    0) FMP_AUDIOBOOKS_COMPLETE=1; date -u +%FT%TZ > "$STATE_DIR/last-complete" ;;
    10) FMP_AUDIOBOOKS_COMPLETE=0
        [ "$stalled" = 1 ] \
          || alert "Not finished after $MAX_DURATION; the next run carries on (normal during the first upload)." ;;
    *) FAIL_MSG="rclone sync to B2 failed (exit $rc); files uploaded so far are kept and the next run retries."; false ;;
  esac
  FMP_OFFSITE_STATUS=ok
  echo "$files" > "$STATE_DIR/last-files"

  # 3. Bucket size, hidden versions included (that's what B2 bills).
  FAIL_MSG=""
  local total=""
  total="$(rclone size --json --b2-versions "$BUCKET_REMOTE" | python3 -c 'import json,sys; print(json.load(sys.stdin)["bytes"])')" || total=""
  FMP_OFFSITE_TOTAL_BYTES="$total"
  FMP_OFFSITE_WARN_BYTES="$(awk -v g="$AUDIOBOOKS_WARN_GB" 'BEGIN { printf "%d", g * 1e9 }')"
  if [ -n "$total" ] && (( total > FMP_OFFSITE_WARN_BYTES )); then
    alert "The audiobook bucket in B2 is $(gb "$total") GB (warning at $AUDIOBOOKS_WARN_GB GB); about \$$(awk -v b="$total" 'BEGIN { printf "%.0f", b / 1e12 * 6.95 }') a month."
  fi
  [ -n "$total" ] && log "bucket holds $(gb "$total") GB with hidden versions"

  log "audiobook backup completed"
  if [ -n "$FMP_ALERTS" ]; then
    write_status warning "Audiobook backup ran with warnings."
  else
    write_status ok "Audiobook backup completed."
  fi
}

main "$@"
