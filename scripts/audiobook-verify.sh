#!/usr/bin/env bash
# Monthly check that the audiobooks in B2 can really be read back
# (docs/AUDIOBOOK_BACKUP.md). Run from the VM.
#
# Picks VERIFY_FILES random books' files (up to VERIFY_MAX_GB in all) that are
# older than two days on the seedbox and already in the backup,
# downloads each from both the seedbox and B2 (decrypting it) and compares the
# contents byte for byte. Nothing is written to disk. Writes
# $STATUS_DIR/audiobooks-verify.json.
set -Eeuo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"

SRC="${SRC:-whatbox-sftp:media/Audiobooks}"
DEST="${DEST:-b2-audiobooks-crypt:}"
EXCLUDE_FILE="${EXCLUDE_FILE:-$SCRIPT_DIR/../infra/seedbox/audiobooks-exclude.txt}"
VERIFY_FILES="${VERIFY_FILES:-20}"
VERIFY_MAX_GB="${VERIFY_MAX_GB:-15}"
STATUS_DIR="${STATUS_DIR:-$HOME/backups/status}"
STATE_DIR="${STATE_DIR:-$HOME/.local/state/fmp-audiobooks}"

log() { echo "[$(date '+%F %T')] $*"; }

export FMP_STARTED_AT FMP_STAMP FMP_ALERTS="" FMP_VERIFY_FILES="" FMP_VERIFY_BYTES="" FMP_VERIFY_DIFFERENCES=""
FMP_STARTED_AT="$(date -u +%FT%TZ)"
FMP_STAMP="$(date +%F)"

write_status() { # status message
  python3 "$SCRIPT_DIR/write_backup_status.py" "$STATUS_DIR" audiobooks-verify "$1" "$2" \
    || log "could not write status file in $STATUS_DIR"
}

on_error() {
  local rc=$?
  log "AUDIOBOOK CHECK FAILED (exit $rc) at line ${BASH_LINENO[0]}"
  write_status failed "${FAIL_MSG:-Audiobook check failed (exit $rc at line ${BASH_LINENO[0]}).} See: journalctl -u fmp-audiobook-verify.service"
  exit "$rc"
}

main() {
  trap on_error ERR
  mkdir -p "$STATE_DIR"
  # Shares the sync's lock: checking while a book is half uploaded would
  # report a difference that isn't one. Waits for a running backup.
  exec 9>"$STATE_DIR/.lock"
  flock 9
  if [ ! -s "$STATE_DIR/last-complete" ]; then
    write_status warning "Check skipped: the first upload to B2 hasn't finished yet."
    log "first upload not finished; skipped"
    return 0
  fi
  local filters=()
  [ -f "$EXCLUDE_FILE" ] && filters=(--exclude-from "$EXCLUDE_FILE")

  FAIL_MSG="Could not list the audiobooks on the seedbox ($SRC)."
  LISTING="$(mktemp)" SAMPLE="$(mktemp)"
  trap 'rm -f "$LISTING" "$SAMPLE"' EXIT
  local listing="$LISTING" sample="$SAMPLE"
  rclone lsf -R --files-only --format sp --separator $'\t' --min-age 2d "${filters[@]}" "$SRC" > "$listing"
  # Only files the backup already holds: the organizer moves books in with
  # their old dates, so "older than two days" alone could pick one that
  # arrives after last night's run. Files missing from B2 are the sync's job.
  FAIL_MSG="Could not list the backup in B2 ($DEST)."
  rclone lsf -R --files-only "$DEST" > "$sample"
  python3 - "$listing" "$sample" <<'PY'
import sys
src, dest = sys.argv[1], sys.argv[2]
have = set(open(dest, encoding="utf-8", errors="surrogateescape").read().splitlines())
rows = [l for l in open(src, encoding="utf-8", errors="surrogateescape") if l.rstrip("\n").partition("\t")[2] in have]
open(src, "w", encoding="utf-8", errors="surrogateescape").writelines(rows)
PY
  FAIL_MSG="No files older than two days that are in both the seedbox and B2 to check."
  [ -s "$listing" ]

  # Random files, skipping any that would take the total past VERIFY_MAX_GB.
  local picked
  picked="$(python3 - "$listing" "$VERIFY_FILES" "$VERIFY_MAX_GB" "$sample" <<'PY'
import random, sys
rows = []
for line in open(sys.argv[1], encoding="utf-8", errors="surrogateescape"):
    size, _, path = line.rstrip("\n").partition("\t")
    if size.isdigit() and path:
        rows.append((int(size), path))
random.shuffle(rows)
want, cap, total, out = int(sys.argv[2]), float(sys.argv[3]) * 1e9, 0, []
for size, path in rows:
    if len(out) >= want:
        break
    if total + size <= cap:
        out.append(path)
        total += size
with open(sys.argv[4], "w", encoding="utf-8", errors="surrogateescape") as f:
    f.write("".join(p + "\n" for p in out))
print(len(out), total)
PY
)"
  read -r FMP_VERIFY_FILES FMP_VERIFY_BYTES <<<"$picked"
  FAIL_MSG="Every candidate file is bigger than VERIFY_MAX_GB ($VERIFY_MAX_GB GB)."
  (( FMP_VERIFY_FILES > 0 ))

  log "comparing $FMP_VERIFY_FILES files between $SRC and $DEST"
  # --combined writes one line per file: "=" same, "*" differs, "+"/"-" on one
  # side only, "!" could not be read (a damaged file in B2 fails to decrypt).
  local rc=0
  rclone check "$SRC" "$DEST" --download --one-way --files-from-raw "$sample" --no-traverse \
    --combined "$listing" && rc=0 || rc=$?
  FMP_VERIFY_DIFFERENCES="$(grep -cv '^= ' "$listing" || true)"
  grep -v '^= ' "$listing" | sed 's/^/  /' || true
  if [ "$rc" != 0 ] || [ "$FMP_VERIFY_DIFFERENCES" != 0 ]; then
    if [ "$FMP_VERIFY_DIFFERENCES" != 0 ]; then
      FAIL_MSG="$FMP_VERIFY_DIFFERENCES of $FMP_VERIFY_FILES checked files in B2 are missing, damaged or don't match the seedbox."
    else
      FAIL_MSG="The check could not read from the seedbox or B2 (rclone exit $rc)."
    fi
    false
  fi
  FMP_VERIFY_DIFFERENCES=0
  write_status ok "Checked $FMP_VERIFY_FILES files from B2 against the seedbox: all match."
  log "all $FMP_VERIFY_FILES files match"
}

main "$@"
