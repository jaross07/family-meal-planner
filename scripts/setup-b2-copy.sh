#!/usr/bin/env bash
# One-time setup on the VM for the second copy of the small backups in
# Backblaze B2 (docs/B2_COPY.md). Run as ubuntu, in a terminal: it asks for the
# B2 key's keyID and applicationKey (the key typed is not shown).
#
# Needs the seedbox backup set up first (it installed restic and made the
# encryption password this shares). Safe to re-run: it keeps the settings file
# and an existing repository.
set -euo pipefail

REPO_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
ENV_FILE="${ENV_FILE:-/etc/default/fmp-b2-copy}"

say() { printf '\n== %s\n' "$*"; }

say "Settings"
if [ ! -f "$ENV_FILE" ]; then
  sudo install -m 0644 "$REPO_DIR/infra/fmp-b2-copy.env.example" "$ENV_FILE"
  echo "Created $ENV_FILE"
fi
set -a; . "$ENV_FILE"; set +a
command -v restic >/dev/null && [ -s "$RESTIC_PASSWORD_FILE" ] \
  || { echo "restic or $RESTIC_PASSWORD_FILE is missing: run scripts/setup-seedbox-backup.sh first."; exit 1; }
echo "Bucket: $B2_BUCKET (change it in $ENV_FILE)"

say "Backblaze B2 key"
replace=y
if [ -f "$B2_ENV_FILE" ]; then
  read -rp "A B2 key is already saved. Replace it? [y/N] " replace
fi
if [[ "$replace" =~ ^[Yy] ]]; then
  read -rp "keyID: " key_id
  read -rsp "applicationKey (not shown): " app_key; echo
  # Both are plain letters, digits, + and /; anything else is a paste mistake.
  [[ "$key_id" =~ ^[A-Za-z0-9]+$ && "$app_key" =~ ^[A-Za-z0-9+/=_-]+$ ]] \
    || { echo "That doesn't look like a keyID and applicationKey; run this again."; exit 1; }
  mkdir -p "$(dirname "$B2_ENV_FILE")"
  (umask 077; printf 'B2_ACCOUNT_ID=%s\nB2_ACCOUNT_KEY=%s\n' "$key_id" "$app_key" > "$B2_ENV_FILE.new")
  mv "$B2_ENV_FILE.new" "$B2_ENV_FILE"
  unset app_key
fi
set -a; . "$B2_ENV_FILE"; set +a

# Check the key and the bucket's settings. Exits 1 when the key can't work.
python3 - "$B2_BUCKET" <<'PY'
import base64, json, os, sys, urllib.error, urllib.request
bucket = sys.argv[1]
auth = base64.b64encode(f"{os.environ['B2_ACCOUNT_ID']}:{os.environ['B2_ACCOUNT_KEY']}".encode()).decode()
def call(url, headers, body=None):
    req = urllib.request.Request(url, headers=headers, data=json.dumps(body).encode() if body else None)
    return json.load(urllib.request.urlopen(req, timeout=30))
try:
    a = call("https://api.backblazeb2.com/b2api/v3/b2_authorize_account", {"Authorization": "Basic " + auth})
    api = a["apiInfo"]["storageApi"]
    found = call(api["apiUrl"] + "/b2api/v3/b2_list_buckets", {"Authorization": a["authorizationToken"]},
                 {"accountId": a["accountId"], "bucketName": bucket})["buckets"]
except urllib.error.HTTPError as e:
    sys.exit(f"Backblaze refused the key ({e.code}). Check the keyID and applicationKey, and that the key is for bucket {bucket}.")
except OSError as e:
    sys.exit(f"Could not reach Backblaze: {e}")
if not found:
    sys.exit(f"The key works but can't see bucket {bucket}. Is the key for that bucket?")
missing = {"listFiles", "readFiles", "writeFiles", "deleteFiles"} - set(api.get("capabilities") or [])
if missing:
    sys.exit("The key is missing " + ", ".join(sorted(missing)) + ". Make a new one with Read and Write.")
print(f"The key can read and write {bucket}.")
if not api.get("bucketId"):
    print("WARNING: this key opens every bucket in the account. A key for this bucket only is safer.")
b = found[0]
if b.get("bucketType") != "allPrivate":
    print(f"WARNING: the bucket is {b.get('bucketType')}; make it Private in the B2 web page.")
days = [r.get("daysFromHidingToDeleting") for r in b.get("lifecycleRules", []) if r.get("fileNamePrefix", "") == ""]
if any(days):
    print(f"Lifecycle: deleted files are kept {next(d for d in days if d)} days.")
else:
    print("WARNING: the bucket keeps all versions, so old backups would never really be deleted.")
    print("         In the B2 web page: Lifecycle Settings, Keep prior versions for 30 days.")
PY

say "Repository b2:$B2_BUCKET:$B2_PREFIX"
export RESTIC_REPOSITORY="b2:$B2_BUCKET:$B2_PREFIX"
if restic cat config >/dev/null 2>&1; then
  echo "Repository already exists."
# init refuses to touch an existing repository, so trying it is safe even when
# the check above failed for another reason (wrong password, network).
elif ! restic init; then
  echo "restic could not create or open the repository; see its message above. If it says"
  echo "unauthorized, make a new Read and Write key for bucket $B2_BUCKET and re-run this."
  exit 1
fi
echo "It is encrypted with the same password as the seedbox backup, which should already be"
echo "in your password manager ($RESTIC_PASSWORD_FILE)."

say "Timer"
for unit in fmp-b2-backup.service fmp-b2-backup.timer; do
  sudo install -m 0644 "$REPO_DIR/infra/systemd/$unit" "/etc/systemd/system/$unit"
done
sudo systemctl daemon-reload
sudo systemctl enable --now fmp-b2-backup.timer
systemctl list-timers 'fmp-b2*'
echo
echo "Next: run the first copy by hand (docs/B2_COPY.md, step 4):"
echo "    sudo systemctl start fmp-b2-backup.service; cat ~/backups/status/b2-copy.json"
