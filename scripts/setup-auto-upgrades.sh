#!/usr/bin/env bash
set -euo pipefail

REPO_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
sudo apt-get update
sudo apt-get install -y unattended-upgrades
sudo cp "$REPO_DIR/infra/51auto-upgrades-local" /etc/apt/apt.conf.d/51auto-upgrades-local
sudo systemctl enable --now unattended-upgrades
