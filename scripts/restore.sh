#!/usr/bin/env bash
# Restore a backup made by scripts/backup.sh. See docs/BACKUP.md.
#
#   restore.sh --drill [DATE]          load the backup into throwaway containers
#                                      and check it; the live stack is untouched
#   restore.sh [--yes] DATE [PART...]  restore into the live stack
#
# DATE is a folder name such as 2026-12-18; --drill defaults to the newest.
# PART is any of: mealie-db planner-db mealie-data tracker
# (default: every part present in the backup).
# When $BACKUP_DIR/DATE is missing and OFFSITE_DEST is set, the folder is
# fetched from off-site first, under a temporary name until its checksums match.
set -Eeuo pipefail

COMPOSE_DIR="${COMPOSE_DIR:-$HOME/family-meal-planner}"
BACKUP_DIR="${BACKUP_DIR:-$HOME/backups}"
MEALIE_VOLUME="${MEALIE_VOLUME:-family-meal-planner_mealie-data}"
OFFSITE_DEST="${OFFSITE_DEST:-}"
PG_IMAGE="${PG_IMAGE:-postgres:16}"
STATUS_DIR="${STATUS_DIR:-$BACKUP_DIR/status}"    # drill.json for the series tracker
SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
export FMP_STARTED_AT FMP_STAMP=""
FMP_STARTED_AT="$(date -u +%FT%TZ)"
DRILL=0

log() { echo "[$(date '+%F %T')] $*"; }
drill_status() { # status message; only the drill reports to the tracker
  [ "$DRILL" = 1 ] || return 0
  python3 "$SCRIPT_DIR/write_backup_status.py" "$STATUS_DIR" drill "$1" "$2" \
    || log "could not write status file in $STATUS_DIR"
}
die() {
  log "ERROR: $*"
  drill_status failed "Restore drill failed: $*. See: journalctl -u fmp-backup-drill.service"
  exit 1
}

usage() { sed -n '2,13p' "$0" | sed 's/^# \{0,1\}//'; exit 2; }

YES=0
while [ $# -gt 0 ]; do
  case "$1" in
    --drill) DRILL=1; shift ;;
    --yes|-y) YES=1; shift ;;
    -h|--help) usage ;;
    -*) die "unknown option $1" ;;
    *) break ;;
  esac
done

DATE="${1:-}"
[ $# -gt 0 ] && shift
if [ -z "$DATE" ]; then
  [ "$DRILL" = 1 ] || usage
  DATE="$( (ls -1 "$BACKUP_DIR" 2>/dev/null || true) | grep -E '^[0-9]{4}-[0-9]{2}-[0-9]{2}$' | sort | tail -n 1 || true)"
  if [ -z "$DATE" ] && [ -n "$OFFSITE_DEST" ]; then
    DATE="$(rclone lsf --dirs-only "${OFFSITE_DEST%/}" | tr -d / | grep -E '^[0-9]{4}-[0-9]{2}-[0-9]{2}$' | sort | tail -n 1 || true)"
  fi
  [ -n "$DATE" ] || die "no backups found"
fi
[[ "$DATE" =~ ^[0-9]{4}-[0-9]{2}-[0-9]{2}$ ]] || die "DATE must look like 2026-12-18"
FMP_STAMP="$DATE"

verify() { # folder
  log "verifying checksums in $1"
  (cd "$1" && sha256sum --quiet -c SHA256SUMS)
}

SRC="$BACKUP_DIR/$DATE"
if [ -d "$SRC" ]; then
  verify "$SRC" || die "$SRC is damaged or incomplete. Move it away to download that day again from off-site"
else
  [ -n "$OFFSITE_DEST" ] || die "$SRC not found and OFFSITE_DEST is not set"
  log "fetching $DATE from ${OFFSITE_DEST%/}"
  # Only a complete, checked download gets the real name: an interrupted one must
  # never pass for a backup. The process id keeps two restores apart.
  FETCH="$SRC.$$.partial"
  trap 'rm -rf "$FETCH" || true' EXIT
  rm -rf "$FETCH"
  mkdir -p "$FETCH"
  rclone copy "${OFFSITE_DEST%/}/$DATE" "$FETCH" || die "could not download $DATE from ${OFFSITE_DEST%/}"
  verify "$FETCH" || die "the off-site copy of $DATE is damaged or incomplete"
  mv -T "$FETCH" "$SRC" || die "could not move the download to $SRC"
  trap - EXIT
fi

TRACKER_FILE="$(cd "$SRC" && ls -1 tracker-*.db 2>/dev/null | head -n 1 || true)"

has() { # part -> is it in this backup?
  case "$1" in
    tracker) [ -n "$TRACKER_FILE" ] ;;
    mealie-data) [ -f "$SRC/$1.tar.gz" ] ;;
    *) [ -f "$SRC/$1.sql.gz" ] ;;
  esac
}

ALL_PARTS=(mealie-db planner-db mealie-data tracker)
if [ $# -gt 0 ]; then PARTS=("$@"); else PARTS=(); for p in "${ALL_PARTS[@]}"; do has "$p" && PARTS+=("$p"); done; fi
for p in "${PARTS[@]}"; do
  [[ " ${ALL_PARTS[*]} " == *" $p "* ]] || die "unknown part $p"
  has "$p" || die "$p is not in the $DATE backup"
done

# ---------------------------------------------------------------- drill
if [ "$DRILL" = 1 ]; then
  trap 'die "unexpected error at line $LINENO"' ERR
  CID=""
  cleanup() { [ -n "$CID" ] && docker rm -f "$CID" >/dev/null 2>&1 || true; }
  trap cleanup EXIT

  drill_db() { # part db
    log "drill: loading $1 into a scratch $PG_IMAGE"
    CID="$(docker run -d --rm -e POSTGRES_PASSWORD=drill -e POSTGRES_DB="$2" "$PG_IMAGE")"
    # Check over TCP: the image's init-time server listens on the socket only.
    for _ in $(seq 90); do
      docker exec "$CID" pg_isready -h 127.0.0.1 -U postgres -d "$2" -q 2>/dev/null && break
      sleep 1
    done
    gzip -dc "$SRC/$1.sql.gz" | docker exec -i "$CID" psql -q -v ON_ERROR_STOP=1 -U postgres -d "$2" >/dev/null
    local tables rows
    tables="$(docker exec "$CID" psql -tA -U postgres -d "$2" -c \
      "select count(*) from information_schema.tables where table_schema='public'")"
    docker exec "$CID" psql -q -U postgres -d "$2" -c "analyze" >/dev/null
    rows="$(docker exec "$CID" psql -tA -U postgres -d "$2" -c \
      "select coalesce(sum(n_live_tup),0) from pg_stat_user_tables")"
    [ "$tables" -gt 0 ] || die "$1 restored with no tables"
    log "drill: $1 OK ($tables tables, ~$rows rows)"
    if [ "$1" = mealie-db ]; then
      log "drill: mealie recipes: $(docker exec "$CID" psql -tA -U postgres -d "$2" -c 'select count(*) from recipes' 2>/dev/null || echo 'n/a')"
    fi
    docker rm -f "$CID" >/dev/null
    CID=""
  }

  for p in "${PARTS[@]}"; do
    case "$p" in
      mealie-db) drill_db mealie-db mealie ;;
      planner-db) drill_db planner-db planner ;;
      mealie-data)
        n="$(tar tzf "$SRC/$p.tar.gz" | wc -l)"
        log "drill: $p OK ($n entries)" ;;
      tracker)
        r="$(python3 -c 'import sqlite3,sys; print(sqlite3.connect(sys.argv[1]).execute("pragma integrity_check").fetchone()[0])' "$SRC/$TRACKER_FILE")"
        [ "$r" = ok ] || die "tracker integrity_check: $r"
        log "drill: $TRACKER_FILE OK" ;;
    esac
  done
  log "drill passed for $DATE"
  drill_status ok "Restore drill passed for the $DATE backup."
  exit 0
fi

# ---------------------------------------------------------------- live restore
cd "$COMPOSE_DIR"
if [ "$YES" != 1 ]; then
  echo "This OVERWRITES live data in $COMPOSE_DIR with the $DATE backup: ${PARTS[*]}"
  read -r -p "Type 'restore' to continue: " ans
  [ "$ans" = restore ] || die "aborted"
fi

service_exists() { docker compose config --services | grep -qx "$1"; }
STOPPED=()
stop() {
  for s in "$@"; do
    [[ " ${STOPPED[*]} " == *" $s "* ]] && continue
    if service_exists "$s"; then
      log "stopping $s"
      docker compose stop "$s"
      STOPPED+=("$s")
    fi
  done
}
restart_stopped() {
  if [ ${#STOPPED[@]} -gt 0 ]; then
    log "starting ${STOPPED[*]}"
    docker compose up -d "${STOPPED[@]}"
  fi
}
trap restart_stopped EXIT

restore_db() { # service user db app
  stop "$4"
  docker compose up -d --wait "$1"
  log "recreating database $3"
  docker compose exec -T "$1" psql -q -v ON_ERROR_STOP=1 -U "$2" -d postgres \
    -c "drop database if exists \"$3\" with (force)" -c "create database \"$3\" owner \"$2\""
  log "loading $SRC/$1.sql.gz"
  gzip -dc "$SRC/$1.sql.gz" | docker compose exec -T "$1" psql -q -v ON_ERROR_STOP=1 -U "$2" -d "$3" >/dev/null
}

replace_dir_from_tar() { # mount-source tarball
  docker run --rm -v "$1":/data -v "$SRC":/backup:ro alpine \
    sh -c 'find /data -mindepth 1 -delete && tar xzf "/backup/$0" -C /data' "$2"
}

for p in "${PARTS[@]}"; do
  case "$p" in
    mealie-db) restore_db mealie-db mealie mealie mealie ;;
    planner-db) restore_db planner-db planner planner planner ;;
    mealie-data)
      stop mealie
      log "replacing volume $MEALIE_VOLUME"
      replace_dir_from_tar "$MEALIE_VOLUME" mealie-data.tar.gz ;;
    tracker)
      stop series-tracker
      mkdir -p "$COMPOSE_DIR/series-tracker/data"
      log "replacing series-tracker/data/tracker.db"
      rm -f "$COMPOSE_DIR"/series-tracker/data/tracker.db-wal "$COMPOSE_DIR"/series-tracker/data/tracker.db-shm
      cp "$SRC/$TRACKER_FILE" "$COMPOSE_DIR/series-tracker/data/tracker.db" ;;
  esac
done

log "restore of $DATE complete: ${PARTS[*]}"
