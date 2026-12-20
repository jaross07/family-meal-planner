#!/usr/bin/env bash
# First-time setup of the series tracker on the VM (PLAN_V3 Session 6). Run as ubuntu from the
# repo checkout; safe to re-run. See docs/DEPLOY.md.
#
#   * adds the tracker's own secrets to .env when they are missing (CALENDAR_TOKEN,
#     SETTINGS_ENCRYPTION_KEY, API_WRITE_SECRET); never changes a value that is already set
#   * checks the keys you must paste in yourself (ABS, providers, CF_ACCESS_AUD)
#   * makes series-tracker/data and ~/backups/status as ubuntu (Docker would make them as root)
#   * builds and starts the container and waits for /api/health
set -euo pipefail

REPO_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
ENV_FILE="$REPO_DIR/.env"
cd "$REPO_DIR"

[ -f "$ENV_FILE" ] || { echo "No $ENV_FILE; this must run in the VM's deploy checkout." >&2; exit 1; }

# Add KEY=generated-value for each empty or missing key; prints what it added (names only).
python3 - "$ENV_FILE" "$(id -u)" "$(id -g)" <<'PY'
import base64, os, re, secrets, sys

path, uid, gid = sys.argv[1:4]
lines = open(path, encoding="utf-8").read().splitlines()

def current(key):
    val = None
    for line in lines:
        m = re.match(rf"\s*{key}\s*=(.*)$", line)
        if m:
            val = m.group(1).strip().strip("'\"")
    return val

def put(key, value):
    for i, line in enumerate(lines):
        if re.match(rf"\s*{key}\s*=", line):
            lines[i] = f"{key}={value}"
            return
    lines.append(f"{key}={value}")

wanted = {
    "CALENDAR_TOKEN": lambda: secrets.token_urlsafe(32),
    "SETTINGS_ENCRYPTION_KEY": lambda: base64.urlsafe_b64encode(os.urandom(32)).decode(),  # Fernet
    "API_WRITE_SECRET": lambda: secrets.token_urlsafe(32),
}
added = []
if not any(l.strip().startswith("# Series tracker") for l in lines):
    lines += ["", "# Series tracker (docs/DEPLOY.md)"]
for key, make in wanted.items():
    if not current(key):
        put(key, make())
        added.append(key)
for key, value in (("TRACKER_UID", uid), ("TRACKER_GID", gid)):
    if value != "1000" and current(key) != value:
        put(key, value)
        added.append(key)
# The Zero Trust team domain (Settings -> Custom pages). The plan's placeholder
# nobleshrew.cloudflareaccess.com is not it, and with it every change in the UI is refused.
TEAM = "https://old-violet-0b7d.cloudflareaccess.com"
if current("CF_ACCESS_TEAM_DOMAIN") in (None, "", "https://nobleshrew.cloudflareaccess.com"):
    put("CF_ACCESS_TEAM_DOMAIN", TEAM)
    added.append("CF_ACCESS_TEAM_DOMAIN")

if added:
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        f.write("\n".join(lines) + "\n")
    os.chmod(tmp, os.stat(path).st_mode & 0o777)
    os.replace(tmp, path)
    print("Added to .env:", ", ".join(added))

need = ["ABS_URL", "ABS_API_TOKEN", "ABS_LIBRARY_ID", "CF_ACCESS_AUD"]
nice = ["HARDCOVER_API_KEY", "GOOGLE_BOOKS_API_KEY", "ABS_COMMUNITY_AUTH"]
missing = [k for k in need if not current(k)]
for k in nice:
    if not current(k):
        print(f"Note: {k} is empty; that provider is skipped.")
if missing:
    print("Fill these in .env, then run this script again:", ", ".join(missing))
    sys.exit(2)
PY

mkdir -p "$REPO_DIR/series-tracker/data" "$HOME/backups/status"

docker compose up -d --build --wait --wait-timeout 600 series-tracker
for _ in $(seq 1 30); do
  if curl -fsS http://127.0.0.1:8790/api/health >/dev/null; then
    echo "Series tracker is up: http://127.0.0.1:8790 on the VM, https://books.nobleshrew.com once the tunnel route exists."
    exit 0
  fi
  sleep 2
done
echo "The container started but /api/health doesn't answer. See: docker compose logs series-tracker" >&2
exit 1
