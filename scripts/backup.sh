#!/usr/bin/env bash
# Nightly backup of the family-meal-planner stack.
#
# Writes one folder per day, $BACKUP_DIR/YYYY-MM-DD/, holding:
#   mealie-db.sql.gz        pg_dump of Mealie's Postgres
#   planner-db.sql.gz       pg_dump of the planner's Postgres (when running)
#   mealie-data.tar.gz      the mealie-data volume (images, assets)
#   chaptarr-config.tar.gz  ./chaptarr/config, logs excluded (when present)
#   tracker-*.db            newest series-tracker snapshot (when present)
#   SHA256SUMS              checksums of everything above
#
# Then, when OFFSITE_DEST is set, copies the folder off the VM with rclone
# (Google Drive in practice), checks the copy against the local files, and
# prunes remote folders older than OFFSITE_RETENTION_DAYS.
# Restore with scripts/restore.sh; see docs/BACKUP.md.
#
# Settings come from the environment (the systemd unit loads
# /etc/default/fmp-backup); everything has a default except OFFSITE_DEST.
set -Eeuo pipefail

COMPOSE_DIR="${COMPOSE_DIR:-$HOME/family-meal-planner}"
BACKUP_DIR="${BACKUP_DIR:-$HOME/backups}"
RETENTION_DAYS="${RETENTION_DAYS:-14}"
MEALIE_VOLUME="${MEALIE_VOLUME:-family-meal-planner_mealie-data}"
OFFSITE_DEST="${OFFSITE_DEST:-}"                  # rclone path, e.g. gdrive:Backups/family-meal-planner
OFFSITE_RETENTION_DAYS="${OFFSITE_RETENTION_DAYS:-30}"
OFFSITE_CHECK="${OFFSITE_CHECK:-check}"           # use cryptcheck if OFFSITE_DEST is an rclone crypt remote
HEALTHCHECK_URL="${HEALTHCHECK_URL:-}"            # optional healthchecks.io-style ping URL
STAMP="${STAMP:-$(date +%F)}"

log() { echo "[$(date '+%F %T')] $*"; }

ping_health() {
  [ -n "$HEALTHCHECK_URL" ] || return 0
  curl -fsS -m 10 --retry 3 -o /dev/null "${HEALTHCHECK_URL}$1" || log "healthcheck ping failed"
}

on_error() {
  local rc=$?
  log "BACKUP FAILED (exit $rc) at line ${BASH_LINENO[0]}"
  ping_health /fail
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
ping_health /start

OUT="$BACKUP_DIR/$STAMP"
WORK="$OUT.partial"
rm -rf "$WORK"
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

if [ -d "$COMPOSE_DIR/chaptarr/config" ]; then
  log "archiving chaptarr config"
  docker run --rm \
    -v "$COMPOSE_DIR/chaptarr/config":/data:ro \
    -v "$WORK":/backup \
    alpine tar czf /backup/chaptarr-config.tar.gz --exclude=./logs -C /data .
fi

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

# Local retention. The second find clears flat files left by the old layout.
find "$BACKUP_DIR" -mindepth 1 -maxdepth 1 -type d -name '20??-??-??' -mtime +"$RETENTION_DAYS" -exec rm -rf {} +
find "$BACKUP_DIR" -maxdepth 1 -type f -name '*.gz' -mtime +"$RETENTION_DAYS" -delete

if [ -n "$OFFSITE_DEST" ]; then
  DEST="${OFFSITE_DEST%/}"
  log "copying to $DEST/$STAMP"
  rclone copy --retries 5 "$OUT" "$DEST/$STAMP"
  rclone "$OFFSITE_CHECK" --one-way "$OUT" "$DEST/$STAMP"
  log "off-site copy verified"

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
else
  log "OFFSITE_DEST not set, backup is local only"
fi

ping_health ""
log "backup completed: $STAMP"
