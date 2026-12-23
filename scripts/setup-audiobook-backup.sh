#!/usr/bin/env bash
# One-time setup on the VM for the audiobook backup to Backblaze B2
# (docs/AUDIOBOOK_BACKUP.md). Run as ubuntu, in a terminal: it asks for the B2
# application key's keyID and applicationKey (the key typed is not shown).
#
# Needs the seedbox backup's ssh key (scripts/setup-seedbox-backup.sh) and a
# private B2 bucket with a key limited to it. Safe to re-run: it keeps the
# settings file and, above all, the encryption passwords of an existing crypt
# remote (new passwords would make the existing backup unreadable).
set -euo pipefail

REPO_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
ENV_FILE=/etc/default/fmp-audiobook-backup
B2_REMOTE=b2-audiobooks
CRYPT_REMOTE=b2-audiobooks-crypt
SFTP_REMOTE=whatbox-sftp

say() { printf '\n== %s\n' "$*"; }
has_remote() { rclone listremotes | grep -qxF "$1:"; }

say "Packages"
command -v rclone >/dev/null || { sudo apt-get update && sudo apt-get install -y rclone; }
rclone version | head -n 1

say "Settings"
if [ ! -f "$ENV_FILE" ]; then
  sudo install -m 0644 "$REPO_DIR/infra/fmp-audiobook-backup.env.example" "$ENV_FILE"
  echo "Created $ENV_FILE"
fi
set -a; . "$ENV_FILE"; set +a
read -rp "B2 bucket name [$B2_BUCKET]: " answer
if [ -n "$answer" ] && [ "$answer" != "$B2_BUCKET" ]; then
  [[ "$answer" =~ ^[A-Za-z0-9-]{6,63}$ ]] || { echo "That isn't a B2 bucket name."; exit 1; }
  sudo sed -i -e "s/^B2_BUCKET=.*/B2_BUCKET=$answer/" \
    -e "s/^BUCKET_REMOTE=.*/BUCKET_REMOTE=$B2_REMOTE:$answer/" "$ENV_FILE"
  B2_BUCKET="$answer"
  BUCKET_REMOTE="$B2_REMOTE:$answer"
fi
echo "Bucket: $B2_BUCKET, folder $B2_PREFIX"

# Seedbox over sftp, with the key the settings backup already uses.
say "Seedbox ($SFTP_REMOTE)"
SEEDBOX_ENV=/etc/default/fmp-seedbox-backup
SEEDBOX_HOST=luckycap33@ranger.whatbox.ca
SEEDBOX_SSH_KEY=$HOME/.ssh/whatbox_backup
if [ -f "$SEEDBOX_ENV" ]; then
  SEEDBOX_HOST="$(sed -n 's/^SEEDBOX_HOST=//p' "$SEEDBOX_ENV" | tail -n 1)"
  SEEDBOX_SSH_KEY="$(sed -n 's/^SEEDBOX_SSH_KEY=//p' "$SEEDBOX_ENV" | tail -n 1)"
fi
if [ ! -f "$SEEDBOX_SSH_KEY" ] || ! ssh-keygen -F "${SEEDBOX_HOST#*@}" >/dev/null; then
  echo "No seedbox ssh key or known host yet: run scripts/setup-seedbox-backup.sh first."
  exit 1
fi
# rclone 1.60 checks the host key against known_hosts_file but can't pick
# which key type to ask for, so it needs every key type the seedbox has (the
# settings backup only saved the ed25519 one). Read them over an ssh
# connection that the saved ed25519 key already verified. Only the types
# rclone 1.60 can parse: it rejects the whole file on a newer one (Whatbox
# also has a post-quantum ssh-mldsa44-ed25519 key).
KNOWN_HOSTS="$HOME/.config/fmp/whatbox_known_hosts"
mkdir -p "$(dirname "$KNOWN_HOSTS")"
ssh -i "$SEEDBOX_SSH_KEY" -o BatchMode=yes -o IdentitiesOnly=yes -o ConnectTimeout=20 "$SEEDBOX_HOST" \
    'cat /etc/ssh/ssh_host_*_key.pub' 2>/dev/null \
  | awk -v h="${SEEDBOX_HOST#*@}" 'NF >= 2 && $1 ~ /^(ssh-ed25519|ssh-rsa|ecdsa-sha2-nistp(256|384|521))$/ && !seen[$1 FS $2]++ { print h, $1, $2 }' \
  > "$KNOWN_HOSTS.new" || true
if [ -s "$KNOWN_HOSTS.new" ]; then
  mv "$KNOWN_HOSTS.new" "$KNOWN_HOSTS"
else
  rm -f "$KNOWN_HOSTS.new"
  echo "Could not read the seedbox's host keys; using ~/.ssh/known_hosts (may fail with 'key mismatch')."
  cp ~/.ssh/known_hosts "$KNOWN_HOSTS"
fi
echo "Seedbox host keys: $(awk '{ print $2 }' "$KNOWN_HOSTS" | paste -sd ' ')"
rclone config create "$SFTP_REMOTE" sftp host="${SEEDBOX_HOST#*@}" user="${SEEDBOX_HOST%@*}" \
  key_file="$SEEDBOX_SSH_KEY" known_hosts_file="$KNOWN_HOSTS" shell_type=unix \
  md5sum_command=md5sum sha1sum_command=sha1sum >/dev/null
echo "Top folders in ${SRC#*:}:"
# Listing first and cutting after: "rclone ... | head" ends rclone with
# SIGPIPE once head has its 5 lines, and pipefail then stopped the script.
listing="$(rclone lsf --dirs-only --max-depth 1 "$SRC")"
printf '%s\n' "$listing" | head -n 5
echo "($(printf '%s\n' "$listing" | grep -c .) folders)"
echo "..."

say "Backblaze B2 ($B2_REMOTE)"
replace=y
if has_remote "$B2_REMOTE"; then
  read -rp "A B2 key is already saved. Replace it? [y/N] " replace
fi
if [[ "$replace" =~ ^[Yy] ]]; then
  read -rp "keyID: " key_id
  read -rsp "applicationKey (not shown): " app_key; echo
  [ -n "$key_id" ] && [ -n "$app_key" ] || { echo "Both are needed."; exit 1; }
  # hard_delete=false: a sync "deletes" by hiding, so the bucket's lifecycle
  # rule keeps the old version for 30 days.
  rclone config create "$B2_REMOTE" b2 account="$key_id" key="$app_key" hard_delete=false >/dev/null
  unset app_key
fi
rclone lsf --max-depth 1 "$B2_REMOTE:$B2_BUCKET" >/dev/null \
  || { echo "The key can't list bucket $B2_BUCKET. Check the bucket name and that the key is for that bucket."; exit 1; }
echo "test $(date -u +%FT%TZ)" | rclone rcat "$B2_REMOTE:$B2_BUCKET/.fmp-setup-test" \
  || { echo "The key can't write to $B2_BUCKET. Make the key Read and Write."; exit 1; }
rclone deletefile "$B2_REMOTE:$B2_BUCKET/.fmp-setup-test"
echo "The key can read and write $B2_BUCKET."

# The 30-day undo window lives in the bucket's lifecycle rule; check it is set.
rclone config dump | python3 -c '
import base64, json, sys, urllib.request
bucket = sys.argv[1]
r = json.load(sys.stdin)[sys.argv[2]]
creds = r["account"] + ":" + r["key"]
auth = base64.b64encode(creds.encode()).decode()
try:
    req = urllib.request.Request("https://api.backblazeb2.com/b2api/v3/b2_authorize_account",
                                 headers={"Authorization": "Basic " + auth})
    a = json.load(urllib.request.urlopen(req, timeout=30))
    api = a["apiInfo"]["storageApi"]
    req = urllib.request.Request(api["apiUrl"] + "/b2api/v3/b2_list_buckets",
                                 data=json.dumps({"accountId": a["accountId"], "bucketName": bucket}).encode(),
                                 headers={"Authorization": a["authorizationToken"]})
    b = json.load(urllib.request.urlopen(req, timeout=30))["buckets"]
except Exception as e:
    print(f"Could not read the bucket settings ({e}); check Lifecycle Settings in the B2 web page.")
    sys.exit(0)
if not b:
    print("Could not read the bucket settings; check Lifecycle Settings in the B2 web page.")
    sys.exit(0)
b = b[0]
kind = b.get("bucketType")
if kind != "allPrivate":
    print(f"WARNING: bucket {bucket} is {kind}; make it Private in the B2 web page.")
days = [x.get("daysFromHidingToDeleting") for x in b.get("lifecycleRules", []) if x.get("fileNamePrefix", "") == ""]
if days and days[0]:
    print(f"Lifecycle: deleted or replaced files are kept {days[0]} days.")
else:
    print("WARNING: no lifecycle rule. In the B2 web page, Lifecycle Settings: Keep prior versions for 30 days.")
    print("         Without it, files the backup removes are kept forever (and billed).")
' "$B2_BUCKET" "$B2_REMOTE"

say "Encryption ($CRYPT_REMOTE)"
if has_remote "$CRYPT_REMOTE"; then
  echo "Keeping the existing crypt remote and its passwords."
  want="$B2_REMOTE:$B2_BUCKET/$B2_PREFIX"
  have="$(rclone config dump | python3 -c 'import json,sys; print(json.load(sys.stdin)[sys.argv[1]].get("remote",""))' "$CRYPT_REMOTE")"
  [ "$have" = "$want" ] || echo "WARNING: it points at $have, not $want. Fix it with: rclone config"
else
  pw() { head -c 33 /dev/urandom | base64 | tr -d '\n/+='; }
  p1="$(pw)" p2="$(pw)"
  rclone config create "$CRYPT_REMOTE" crypt remote="$B2_REMOTE:$B2_BUCKET/$B2_PREFIX" \
    filename_encryption=standard directory_name_encryption=true \
    password="$p1" password2="$p2" --obscure >/dev/null
  unset p1 p2
  echo "Created $CRYPT_REMOTE with new random passwords."
fi

say "Timers"
# The units run the scripts from the VM's main checkout; until this is merged
# and deployed there, leave them off (setup run from a test checkout).
if [ ! -x /home/ubuntu/family-meal-planner/scripts/audiobook-sync.sh ]; then
  echo "~/family-meal-planner doesn't have the audiobook scripts yet (not merged/deployed),"
  echo "so the timers are not installed. Re-run this script from there after the merge."
else
  for unit in fmp-audiobook-sync.service fmp-audiobook-sync.timer fmp-audiobook-verify.service fmp-audiobook-verify.timer; do
    sudo install -m 0644 "$REPO_DIR/infra/systemd/$unit" "/etc/systemd/system/$unit"
  done
  sudo systemctl daemon-reload
  sudo systemctl enable --now fmp-audiobook-sync.timer fmp-audiobook-verify.timer
  systemctl list-timers 'fmp-audiobook*'
fi

say "SAVE THIS in your password manager (as a secure note)"
echo "Without it the audiobook backup can't be read if the VM is lost. It is an"
echo "rclone config: paste it into rclone.conf on any computer to restore from B2."
echo
# Straight from rclone.conf: "rclone config show" hides the crypt passwords,
# and a copy without them can't decrypt anything.
awk -v a="[$B2_REMOTE]" -v b="[$CRYPT_REMOTE]" '/^\[/ { p = ($0 == a || $0 == b) } p' "$(rclone config file | tail -n 1)"
echo
echo "Next: start the first upload (docs/AUDIOBOOK_BACKUP.md, step 4):"
echo "    sudo systemctl start --no-block fmp-audiobook-sync.service"
