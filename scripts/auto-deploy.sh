#!/usr/bin/env bash
# Pull main from GitHub and rebuild the stack when it changed. Run by fmp-auto-deploy.timer
# (scripts/setup-auto-deploy.sh) as ubuntu; safe to run by hand. See docs/DEPLOY.md.
#
#   scripts/auto-deploy.sh           deploy if main has new commits
#   scripts/auto-deploy.sh --force   also retry a commit whose deploy already failed, and run
#                                    inside the backup window
#
# What it does, in order:
#   * skips while a backup or drill might be running (03:00-04:59 Pacific, or any fmp-*backup*
#     or fmp-*drill* unit active), so a container restart never lands in the middle of one;
#   * skips while a long series tracker job runs: the Usenet sweep or the catalog sync keeps a
#     series-tracker/data/*.running file fresh; one older than 30 minutes is a leftover;
#   * refuses (and reports) when the checkout isn't on main or has local edits to tracked files;
#   * fetches origin/main; nothing to do when it is already deployed;
#   * fast-forwards, then `docker compose up -d --build --remove-orphans --wait`. A failed build
#     leaves the old containers running. A commit that failed is not retried every run (use
#     --force, or push a fix);
#   * writes ~/backups/status/deploy.json, which the series tracker shows next to the backups.
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO_DIR="$(cd "$SCRIPT_DIR/.." && pwd)"
BRANCH="${AUTO_DEPLOY_BRANCH:-main}"
STATUS_DIR="${STATUS_DIR:-$HOME/backups/status}"
STATE_DIR="${AUTO_DEPLOY_STATE_DIR:-${XDG_STATE_HOME:-$HOME/.local/state}/fmp-auto-deploy}"
QUIET_FROM="${AUTO_DEPLOY_QUIET_FROM:-3}"   # Pacific hour the backup window starts (inclusive)
QUIET_UNTIL="${AUTO_DEPLOY_QUIET_UNTIL:-5}" # ...and ends (exclusive)
WAIT_TIMEOUT="${AUTO_DEPLOY_WAIT_TIMEOUT:-600}"
FETCH_FAILS_BEFORE_ALERT="${AUTO_DEPLOY_FETCH_FAILS_BEFORE_ALERT:-8}" # 2 hours at 15 minutes
export GIT_TERMINAL_PROMPT=0 # never hang on a password prompt under systemd

log() { echo "$(date -u +%FT%TZ) auto-deploy: $*"; }

STARTED_AT="$(date -u +%FT%TZ)"
TARGET=""

status() { # ok|warning|failed message
  mkdir -p "$STATUS_DIR"
  echo "$1" >"$STATE_DIR/last_status"
  FMP_STARTED_AT="$STARTED_AT" FMP_STAMP="${TARGET:0:12}" \
    python3 "$SCRIPT_DIR/write_backup_status.py" "$STATUS_DIR" deploy "$1" "$2" ||
    log "could not write the status file"
}

fail() { # message; remembers the commit so the next runs don't rebuild it again
  log "FAILED: $1"
  [ -n "$TARGET" ] && echo "$TARGET" >"$STATE_DIR/failed"
  status failed "$1"
  exit 1
}

main() {
  local force=0
  [ "${1:-}" = "--force" ] && force=1

  mkdir -p "$STATE_DIR"
  exec 9>"$STATE_DIR/lock"
  if ! flock -n 9; then
    log "another deploy is running; skipped"
    exit 0
  fi

  if [ "$force" = 0 ]; then
    local hour
    hour=$((10#$(TZ=America/Los_Angeles date +%H)))
    if [ "$hour" -ge "$QUIET_FROM" ] && [ "$hour" -lt "$QUIET_UNTIL" ]; then
      log "backup window (${QUIET_FROM}:00-${QUIET_UNTIL}:00 Pacific); skipped"
      exit 0
    fi
    if systemctl list-units --state=activating,active --no-legend 'fmp-*backup*.service' 'fmp-*drill*.service' 2>/dev/null | grep -q .; then
      log "a backup or drill is running; skipped"
      exit 0
    fi
    local busy
    busy="$(find "$REPO_DIR/series-tracker/data" -maxdepth 1 -name '*.running' -mmin -30 2>/dev/null | head -n 1 || true)"
    if [ -n "$busy" ]; then
      log "a series tracker job is running ($(basename "$busy" .running)); skipped"
      exit 0
    fi
  fi

  cd "$REPO_DIR"
  local branch
  branch="$(git symbolic-ref --quiet --short HEAD || echo detached)"
  [ "$branch" = "$BRANCH" ] || fail "The VM checkout is on '$branch', not $BRANCH, so updates aren't deployed. Run: git -C $REPO_DIR switch $BRANCH"
  git diff --quiet HEAD -- || fail "The VM checkout has local edits to tracked files, so updates aren't deployed. See: git -C $REPO_DIR status"

  # A GitHub or network blip is normal; only a fetch failing for hours is worth a red banner.
  if ! git fetch --quiet origin "$BRANCH"; then
    local fails
    fails=$(($(cat "$STATE_DIR/fetch_fails" 2>/dev/null || echo 0) + 1))
    echo "$fails" >"$STATE_DIR/fetch_fails"
    [ "$fails" -ge "$FETCH_FAILS_BEFORE_ALERT" ] &&
      fail "git fetch from GitHub has failed $fails times in a row (network or credentials)."
    log "git fetch failed ($fails in a row); will retry"
    exit 0
  fi
  rm -f "$STATE_DIR/fetch_fails"
  TARGET="$(git rev-parse FETCH_HEAD)"
  local head deployed failed
  head="$(git rev-parse HEAD)"
  deployed="$(cat "$STATE_DIR/deployed" 2>/dev/null || true)"
  failed="$(cat "$STATE_DIR/failed" 2>/dev/null || true)"

  if [ "$head" = "$TARGET" ] && [ "$deployed" = "$TARGET" ]; then
    # Up to date. Clear a red banner left by a problem that has since been fixed on the VM
    # (a branch switched back, local edits undone, GitHub reachable again).
    if [ "$(cat "$STATE_DIR/last_status" 2>/dev/null || echo ok)" != ok ]; then
      status ok "Up to date at ${TARGET:0:12}: $(git log -1 --format=%s "$TARGET" | cut -c1-200)"
    fi
    exit 0 # otherwise no status write, so deploy.json keeps the last real deploy
  fi
  if [ "$force" = 0 ] && [ "$failed" = "$TARGET" ]; then
    log "${TARGET:0:12} already failed; waiting for a new commit (or run with --force)"
    exit 0
  fi

  if [ "$head" != "$TARGET" ]; then
    git merge --quiet --ff-only FETCH_HEAD ||
      fail "The VM checkout can't fast-forward to origin/$BRANCH (it has its own commits)."
    log "updated ${head:0:12} -> ${TARGET:0:12}"
  fi

  log "building and starting the stack at ${TARGET:0:12}"
  docker compose up -d --build --remove-orphans --wait --wait-timeout "$WAIT_TIMEOUT" ||
    fail "docker compose up failed at ${TARGET:0:12}; the previous containers keep running where the build failed. See: journalctl -u fmp-auto-deploy.service"

  echo "$TARGET" >"$STATE_DIR/deployed"
  rm -f "$STATE_DIR/failed"
  # Old image layers and build cache would otherwise fill the disk one deploy at a time.
  docker image prune -f >/dev/null || true
  docker builder prune -f --filter until=168h >/dev/null || true

  local subject
  subject="$(git log -1 --format=%s "$TARGET" | cut -c1-200)"
  log "deployed ${TARGET:0:12}: $subject"
  status ok "Deployed ${TARGET:0:12}: $subject"
}

# Everything is inside main() so bash has read the whole script before git can replace it.
main "$@"
