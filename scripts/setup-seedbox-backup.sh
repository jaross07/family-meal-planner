#!/usr/bin/env bash
# One-time setup on the VM for the seedbox backup (docs/SEEDBOX_BACKUP.md).
# Run as ubuntu, in a terminal (it asks for the Whatbox password once, to add
# the backup key there). Safe to re-run: it keeps an existing key, password
# file, settings file and repository.
#
# Needs the rclone remote "r2" from the VM backup setup (docs/BACKUP.md).
set -euo pipefail

REPO_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
ENV_FILE=/etc/default/fmp-seedbox-backup
RESTIC_MIN=0.16.0
RESTIC_PIN=0.20.0   # downloaded from GitHub when apt's restic is older than RESTIC_MIN

say() { printf '\n== %s\n' "$*"; }
ver_ge() { [ "$(printf '%s\n%s\n' "$2" "$1" | sort -V | head -n 1)" = "$2" ]; }

say "Packages"
need=()
for c in rsync python3 rclone; do command -v "$c" >/dev/null || need+=("$c"); done
command -v restic >/dev/null || need+=(restic)
if (( ${#need[@]} )); then
  sudo apt-get update
  sudo apt-get install -y "${need[@]}"
fi
have="$(restic version | awk '{ print $2 }')"
if ! ver_ge "$have" "$RESTIC_MIN"; then
  echo "apt's restic is $have; installing restic $RESTIC_PIN from GitHub into /usr/local/bin"
  arch="$(dpkg --print-architecture)"
  tmp="$(mktemp -d)"
  base="https://github.com/restic/restic/releases/download/v$RESTIC_PIN"
  curl -fsSL -o "$tmp/restic.bz2" "$base/restic_${RESTIC_PIN}_linux_${arch}.bz2"
  curl -fsSL -o "$tmp/SHA256SUMS" "$base/SHA256SUMS"
  want="$(awk -v f="restic_${RESTIC_PIN}_linux_${arch}.bz2" '$2 == f || $2 == "*" f { print $1 }' "$tmp/SHA256SUMS")"
  [ -n "$want" ] && echo "$want  $tmp/restic.bz2" | sha256sum -c -
  bunzip2 "$tmp/restic.bz2"
  sudo install -m 0755 "$tmp/restic" /usr/local/bin/restic
  rm -rf "$tmp"
  hash -r
fi
restic version

if [ ! -f "$ENV_FILE" ]; then
  sudo install -m 0644 "$REPO_DIR/infra/fmp-seedbox-backup.env.example" "$ENV_FILE"
  echo "Created $ENV_FILE"
fi
set -a; . "$ENV_FILE"; set +a

say "SSH key for the seedbox"
mkdir -p ~/.ssh && chmod 700 ~/.ssh
if [ ! -f "$SEEDBOX_SSH_KEY" ]; then
  ssh-keygen -t ed25519 -N '' -C "fmp-seedbox-backup@$(hostname)" -f "$SEEDBOX_SSH_KEY"
fi
host="${SEEDBOX_HOST#*@}"
if ! ssh-keygen -F "$host" >/dev/null; then
  ssh-keyscan -t ed25519 "$host" 2>/dev/null >> ~/.ssh/known_hosts
  echo "Added $host to known_hosts:"
  ssh-keygen -lf <(ssh-keygen -F "$host" | grep -v '^#')
fi
ssh_ok() { ssh -i "$SEEDBOX_SSH_KEY" -o BatchMode=yes -o IdentitiesOnly=yes -o ConnectTimeout=20 "$SEEDBOX_HOST" true 2>/dev/null; }
if ! ssh_ok; then
  echo "Adding the backup key to $SEEDBOX_HOST; enter your Whatbox password when asked."
  ssh-copy-id -i "$SEEDBOX_SSH_KEY.pub" "$SEEDBOX_HOST"
fi
ssh_ok && echo "ssh to $SEEDBOX_HOST with the backup key works."

say "restic repository $RESTIC_REPOSITORY"
mkdir -p "$(dirname "$RESTIC_PASSWORD_FILE")"
if [ ! -f "$RESTIC_PASSWORD_FILE" ]; then
  (umask 077; head -c 32 /dev/urandom | base64 | tr -d '\n' > "$RESTIC_PASSWORD_FILE")
  echo "Created the repository password in $RESTIC_PASSWORD_FILE."
fi
chmod 600 "$RESTIC_PASSWORD_FILE"
if restic cat config >/dev/null 2>&1; then
  echo "Repository already exists."
else
  restic init
fi
echo
echo "SAVE THIS PASSWORD in your password manager. Without it the seedbox backups cannot be read:"
echo
echo "    $(cat "$RESTIC_PASSWORD_FILE")"

say "Timers"
for unit in fmp-seedbox-backup.service fmp-seedbox-backup.timer fmp-seedbox-drill.service fmp-seedbox-drill.timer; do
  sudo install -m 0644 "$REPO_DIR/infra/systemd/$unit" "/etc/systemd/system/$unit"
done
sudo systemctl daemon-reload
sudo systemctl enable --now fmp-seedbox-backup.timer fmp-seedbox-drill.timer
systemctl list-timers 'fmp-seedbox*'
echo
echo "Next: run the first backup by hand (docs/SEEDBOX_BACKUP.md, step 3)."
