#!/usr/bin/env bash
# Install the auto-deploy timer on the VM: every MINUTES (default 15) it pulls main from GitHub
# and rebuilds the stack when it changed (scripts/auto-deploy.sh, docs/DEPLOY.md).
# Run as ubuntu (uses sudo). Safe to re-run, e.g. to change the interval:
#   scripts/setup-auto-deploy.sh 60
set -euo pipefail

REPO_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
MINUTES="${1:-15}"
[[ "$MINUTES" =~ ^[0-9]+$ ]] && [ "$MINUTES" -ge 5 ] || { echo "MINUTES must be a whole number, 5 or more" >&2; exit 1; }

cd "$REPO_DIR"
branch="$(git symbolic-ref --quiet --short HEAD || echo detached)"
if [ "$branch" != main ]; then
  echo "This checkout is on '$branch'. Switch it to main first: git switch main" >&2
  exit 1
fi
# The timer runs without a terminal, so GitHub must not ask for a password.
if ! GIT_TERMINAL_PROMPT=0 git fetch --quiet origin main; then
  echo "git fetch needs a password here. Give the VM a read-only deploy key first (docs/DEPLOY.md)." >&2
  exit 1
fi

for unit in fmp-auto-deploy.service fmp-auto-deploy.timer; do
  sudo install -m 0644 "$REPO_DIR/infra/systemd/$unit" "/etc/systemd/system/$unit"
done
sudo mkdir -p /etc/systemd/system/fmp-auto-deploy.timer.d
# An empty OnUnitActiveSec= clears every On*Sec trigger of the timer, not just
# that one, so the boot and start triggers are set again here; without them the
# timer never fires (found on the VM 2026-12-23: it had not run since setup).
printf '[Timer]\nOnUnitActiveSec=\nOnBootSec=5min\nOnActiveSec=1min\nOnUnitActiveSec=%smin\n' "$MINUTES" |
  sudo tee /etc/systemd/system/fmp-auto-deploy.timer.d/interval.conf >/dev/null
sudo systemctl daemon-reload
sudo systemctl enable --now fmp-auto-deploy.timer
echo "Auto-deploy checks GitHub every $MINUTES minutes (skipped 03:00-04:59 Pacific for backups)."
systemctl list-timers fmp-auto-deploy.timer
