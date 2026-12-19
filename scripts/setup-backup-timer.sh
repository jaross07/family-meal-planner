#!/usr/bin/env bash
# Install the nightly backup and weekly restore-drill timers on the VM.
# Run once as ubuntu (uses sudo). Safe to re-run; keeps an existing
# /etc/default/fmp-backup.
set -euo pipefail

REPO_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"

if ! command -v rclone >/dev/null; then
  sudo apt-get update
  sudo apt-get install -y rclone
fi

if [ ! -f /etc/default/fmp-backup ]; then
  sudo install -m 0644 "$REPO_DIR/infra/fmp-backup.env.example" /etc/default/fmp-backup
  echo "Created /etc/default/fmp-backup; check OFFSITE_DEST in it."
fi

for unit in fmp-backup.service fmp-backup.timer fmp-backup-drill.service fmp-backup-drill.timer; do
  sudo install -m 0644 "$REPO_DIR/infra/systemd/$unit" "/etc/systemd/system/$unit"
done
sudo systemctl daemon-reload
sudo systemctl enable --now fmp-backup.timer fmp-backup-drill.timer
systemctl list-timers 'fmp-backup*'
