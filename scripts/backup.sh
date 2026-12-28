#!/usr/bin/env bash
# Nightly backup of the family-meal-planner stack.
#
# Writes one folder per day, $BACKUP_DIR/YYYY-MM-DD/, holding:
#   mealie-db.sql.gz        pg_dump of Mealie's Postgres
#   planner-db.sql.gz       pg_dump of the planner's Postgres (when running)
#   mealie-data.tar.gz      the mealie-data volume (images, assets)
#   tracker-*.db            newest series-tracker snapshot (when present)
#   SHA256SUMS              checksums of everything above
#
# Then, when OFFSITE_DEST is set, copies the folder off the VM with rclone
# (Cloudflare R2 in practice), checks the copy against the local files, and
# prunes remote folders older than OFFSITE_RETENTION_DAYS. It also watches the
# total size off-site: past OFFSITE_WARN_GB it sends a warning; if a copy would
# take it past OFFSITE_MAX_GB it deletes the oldest remote folders first (never
# below OFFSITE_MIN_KEEP days), and if that is not enough it stops and alerts.
# Restore with scripts/restore.sh; see docs/BACKUP.md.
#
# Settings come from the environment (the systemd unit loads
# /etc/default/fmp-backup); everything has a default except OFFSITE_DEST.
set -Eeuo pipefail

COMPOSE_DIR="${COMPOSE_DIR:-$HOME/family-meal-planner}"
BACKUP_DIR="${BACKUP_DIR:-$HOME/backups}"
RETENTION_DAYS="${RETENTION_DAYS:-14}"
MEALIE_VOLUME="${MEALIE_VOLUME:-family-meal-planner_mealie-data}"
OFFSITE_DEST="${OFFSITE_DEST:-}"                  # rclone path, e.g. r2:fmp-backups/family-meal-planner
OFFSITE_RETENTION_DAYS="${OFFSITE_RETENTION_DAYS:-30}"
OFFSITE_CHECK="${OFFSITE_CHECK:-check}"           # use cryptcheck if OFFSITE_DEST is an rclone crypt remote
OFFSITE_WARN_GB="${OFFSITE_WARN_GB:-4}"           # warn when off-site total passes this
OFFSITE_MAX_GB="${OFFSITE_MAX_GB:-8}"             # never let off-site total pass this
OFFSITE_MIN_KEEP="${OFFSITE_MIN_KEEP:-7}"         # nightly folders the size cap may not prune below
STATUS_DIR="${STATUS_DIR:-$BACKUP_DIR/status}"    # backup.json for the series tracker; see docs/BACKUP.md
STAMP="${STAMP:-$(date +%F)}"
SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"

log() { echo "[$(date '+%F %T')] $*"; }

# Status file fields, filled in as the run goes (see write_backup_status.py).
export FMP_STARTED_AT FMP_STAMP="$STAMP" FMP_ALERTS="" FMP_LOCAL_PATH="" FMP_LOCAL_BYTES="" \
  FMP_OFFSITE_DEST="$OFFSITE_DEST" FMP_OFFSITE_STATUS="disabled" FMP_OFFSITE_TOTAL_BYTES="" \
  FMP_OFFSITE_WARN_BYTES="" FMP_OFFSITE_MAX_BYTES="" FMP_OFFSITE_PRUNED=""
FMP_STARTED_AT="$(date -u +%FT%TZ)"

alert() { # message: logged, and shown by the tracker
  log "ALERT: $1"
  FMP_ALERTS+="$1"$'\n'
}

write_status() { # status message
  python3 "$SCRIPT_DIR/write_backup_status.py" "$STATUS_DIR" backup "$1" "$2" \
    || log "could not write status file in $STATUS_DIR"
}

on_error() {
  local rc=$?
  log "BACKUP FAILED (exit $rc) at line ${BASH_LINENO[0]}"
  [ "$FMP_OFFSITE_STATUS" = copying ] && FMP_OFFSITE_STATUS=failed
  write_status failed "Backup failed (exit $rc at line ${BASH_LINENO[0]}). See: journalctl -u fmp-backup.service"
  exit "$rc"
}
trap on_error ERR

mkdir -p "$BACKUP_DIR"
exec 9>"$BACKUP_DIR/.backup.lock"
if ! flock -n 9; then
  log "another backup is already running"
  exit 1
fi

cd "$COMPOSE_DIR"

OUT="$BACKUP_DIR/$STAMP"
WORK="$OUT.partial"
# A failed run takes its unfinished folder with it. One that was killed outright
# can't, so clear those here; the lock means no other backup is using them.
trap 'rm -rf "$WORK" || true' EXIT
find "$BACKUP_DIR" -mindepth 1 -maxdepth 1 -type d -name '20??-??-??.partial' -exec rm -rf {} + \
  || log "could not clear an old .partial folder"
# The same for restore downloads, which don't take the lock: only day-old ones.
find "$BACKUP_DIR" -mindepth 1 -maxdepth 1 -type d -name '20??-??-??.*partial' -ctime +0 -exec rm -rf {} + \
  || log "could not clear an old restore download"
rm -rf "$WORK"   # must start empty, or its old files would join tonight's checksums
mkdir -p "$WORK"

is_running() {
  docker compose ps --services --filter "status=running" | grep -qx "$1"
}

dump_db() { # service user db
  local file="$WORK/$1.sql.gz"
  log "dumping $1"
  docker compose exec -T "$1" pg_dump -U "$2" --no-owner --no-privileges "$3" | gzip > "$file"
  # pg_dump writes this trailer only when it finishes cleanly.
  if ! gzip -dc "$file" | tail -n 5 | grep -q "PostgreSQL database dump complete"; then
    log "$1 dump is incomplete"
    return 1
  fi
}

dump_db mealie-db mealie mealie
if is_running planner-db; then
  dump_db planner-db planner planner
else
  log "planner-db not running, skipped"
fi

log "archiving $MEALIE_VOLUME"
docker run --rm \
  -v "$MEALIE_VOLUME":/data:ro \
  -v "$WORK":/backup \
  alpine tar czf /backup/mealie-data.tar.gz -C /data .

# series-tracker writes its own consistent snapshots; never copy the live db.
TRACKER_SNAP="$(ls -1t "$COMPOSE_DIR"/series-tracker/data/backups/tracker-*.db 2>/dev/null | head -n 1 || true)"
if [ -n "$TRACKER_SNAP" ]; then
  log "copying $(basename "$TRACKER_SNAP")"
  cp -p "$TRACKER_SNAP" "$WORK/"
fi

# The archives come out of containers as root; hand them back to this user.
docker run --rm -v "$WORK":/backup alpine chown -R "$(id -u):$(id -g)" /backup

for f in "$WORK"/*.gz; do gzip -t "$f"; done
(cd "$WORK" && sha256sum -- * > SHA256SUMS)

rm -rf "$OUT"
mv "$WORK" "$OUT"
log "local backup written to $OUT ($(du -sh "$OUT" | cut -f1))"
FMP_LOCAL_PATH="$OUT"
FMP_LOCAL_BYTES="$(du -sb "$OUT" | cut -f1)"

# Local retention. The second find clears flat files left by the old layout.
find "$BACKUP_DIR" -mindepth 1 -maxdepth 1 -type d -name '20??-??-??' -mtime +"$RETENTION_DAYS" -exec rm -rf {} +
find "$BACKUP_DIR" -maxdepth 1 -type f -name '*.gz' -mtime +"$RETENTION_DAYS" -delete

gb() { awk -v b="$1" 'BEGIN { printf "%.2f", b / 1e9 }'; }

# "YYYY-MM-DD bytes" for each dated folder off-site, oldest first.
remote_usage() {
  rclone lsf -R --files-only --format ps --separator ';' "$DEST" |
    awk -F';' '{ split($1, p, "/"); if (p[1] ~ /^[0-9][0-9][0-9][0-9]-[0-9][0-9]-[0-9][0-9]$/) s[p[1]] += $2 }
               END { for (d in s) print d, s[d] }' | sort
}

if [ -n "$OFFSITE_DEST" ]; then
  DEST="${OFFSITE_DEST%/}"
  MAX_BYTES="$(awk -v g="$OFFSITE_MAX_GB" 'BEGIN { printf "%d", g * 1e9 }')"
  WARN_BYTES="$(awk -v g="$OFFSITE_WARN_GB" 'BEGIN { printf "%d", g * 1e9 }')"
  TODAY_BYTES="$FMP_LOCAL_BYTES"
  FMP_OFFSITE_WARN_BYTES="$WARN_BYTES"
  FMP_OFFSITE_MAX_BYTES="$MAX_BYTES"

  # Size cap: make room before copying, oldest first, keeping OFFSITE_MIN_KEEP.
  mapfile -t OLDER < <(remote_usage | { grep -v "^$STAMP " || true; })
  USED=0
  for row in "${OLDER[@]}"; do USED=$(( USED + ${row#* } )); done
  START_USED=$USED
  # Work out what would have to go first; delete nothing unless that is enough.
  PRUNED=()
  i=0
  while (( USED + TODAY_BYTES > MAX_BYTES )) && (( ${#OLDER[@]} - i >= OFFSITE_MIN_KEEP )); do
    USED=$(( USED - ${OLDER[$i]#* } ))
    PRUNED+=("${OLDER[$i]% *}")
    i=$(( i + 1 ))
  done
  if (( USED + TODAY_BYTES > MAX_BYTES )); then
    FMP_OFFSITE_STATUS=skipped
    FMP_OFFSITE_TOTAL_BYTES="$START_USED"
    alert "Not copied off-site: off-site holds $(gb "$START_USED") GB; tonight's $(gb "$TODAY_BYTES") GB would pass the ${OFFSITE_MAX_GB} GB cap even keeping only ${OFFSITE_MIN_KEEP} days, so nothing was deleted or copied. Local copy is fine. Raise OFFSITE_MAX_GB or lower OFFSITE_MIN_KEEP in /etc/default/fmp-backup."
    write_status failed "Local backup OK, but it was not copied off-site: the size cap was reached."
    exit 1
  fi
  if (( ${#PRUNED[@]} > 0 )); then
    for d in "${PRUNED[@]}"; do
      log "size cap: pruning off-site $d"
      rclone purge "$DEST/$d"
      FMP_OFFSITE_PRUNED+="$d"$'\n'
    done
    alert "Size cap reached: deleted ${#PRUNED[@]} oldest off-site backups (${PRUNED[0]} to ${PRUNED[-1]}) to stay under ${OFFSITE_MAX_GB} GB. Backups are growing; check recipe photos."
  fi

  FMP_OFFSITE_STATUS=copying
  log "copying to $DEST/$STAMP"
  rclone copy --retries 5 "$OUT" "$DEST/$STAMP"
  rclone "$OFFSITE_CHECK" --one-way "$OUT" "$DEST/$STAMP"
  log "off-site copy verified"
  FMP_OFFSITE_STATUS=ok

  # Prune by the date in the folder name, not file times, and only after
  # today's copy is verified, so the newest folder always survives.
  CUTOFF="$(date -d "$STAMP -$OFFSITE_RETENTION_DAYS days" +%F)"
  rclone lsf --dirs-only "$DEST" | tr -d / | { grep -E '^[0-9]{4}-[0-9]{2}-[0-9]{2}$' || true; } |
    while read -r d; do
      if [[ "$d" < "$CUTOFF" ]]; then
        log "pruning off-site $d"
        rclone purge "$DEST/$d"
      fi
    done

  TOTAL=0
  while read -r _ bytes; do TOTAL=$(( TOTAL + bytes )); done < <(remote_usage)
  FMP_OFFSITE_TOTAL_BYTES="$TOTAL"
  log "off-site total: $(gb "$TOTAL") GB (warn at ${OFFSITE_WARN_GB}, cap ${OFFSITE_MAX_GB})"
  if (( TOTAL > WARN_BYTES )); then
    alert "Off-site backups are at $(gb "$TOTAL") GB (warning at ${OFFSITE_WARN_GB} GB, cap ${OFFSITE_MAX_GB} GB, R2 free tier 10 GB)."
  fi
else
  log "OFFSITE_DEST not set, backup is local only"
fi

log "backup completed: $STAMP"
if [ -n "$FMP_ALERTS" ]; then
  write_status warning "Backup completed with warnings."
else
  write_status ok "Backup completed."
fi
