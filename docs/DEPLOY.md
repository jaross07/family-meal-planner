# Deploying to the VM

Everything in this repo runs as one `docker compose` stack in `~/family-meal-planner` on the
Oracle VM (`ubuntu@100.77.98.36`). Once auto-deploy is set up, merging to `main` is the deploy:
the VM checks GitHub every 15 minutes and rebuilds when `main` changed.

From Windows:

```powershell
ssh -i "F:\oci ssh key\ssh-key-2026-11-10.key" ubuntu@100.77.98.36
```

## Auto-deploy

`fmp-auto-deploy.timer` runs [`scripts/auto-deploy.sh`](../scripts/auto-deploy.sh) every 15
minutes. Each run:

1. Skips between 03:00 and 04:59 Pacific, the nightly backup (03:15), seedbox backup (04:00)
   and Sunday drill (04:30) window. It also skips whenever a backup or drill unit is still
   running, which covers the seedbox drill at 05:00 Sundays and any backup that runs long, so a
   restart never lands in the middle of one. And it waits while the series tracker's catalog
   sync or Usenet sweep runs. A catalog sync that hangs is stopped after 4 hours and shows as
   failed under Settings → Jobs & backups in the tracker, so it can't hold up deploys for longer.
2. Refuses, and reports it, when the VM checkout isn't on `main` or has local edits to tracked
   files. It never discards anything on the VM.
3. Fetches `origin/main`. If that commit is already deployed, it stops there (a check with
   nothing new is one `git fetch`).
4. Fast-forwards the checkout and runs
   `docker compose up -d --build --remove-orphans --wait`. If the build fails, the old
   containers keep running. A commit that failed isn't rebuilt every 15 minutes: push a fix,
   or run `scripts/auto-deploy.sh --force` after fixing the VM.
5. Prunes dangling images and build cache older than a week, so deploys don't fill the disk.
6. Writes `~/backups/status/deploy.json` (same format as the backup status files in
   [BACKUP.md](BACKUP.md#status-files), `kind` `deploy`, `stamp` the commit). The series
   tracker shows it under Settings → Jobs & backups, and a failed deploy puts a red banner on
   every page. Runs with nothing new don't rewrite it, so its time is the last real deploy,
   except that the first run after a problem is fixed on the VM writes "Up to date" to clear
   the banner. A failed `git fetch` is only reported after 8 in a row (2 hours), so a GitHub
   or network blip doesn't raise an alarm.

What it doesn't do: reinstall systemd units, or touch `.env`. When a PR changes
`infra/systemd/*` or adds `.env` keys, run that PR's setup script by hand once.

Set it up (once, as ubuntu, after the checks below):

```bash
cd ~/family-meal-planner
scripts/setup-auto-deploy.sh        # every 15 minutes; e.g. `... 60` for hourly
```

Check on it:

```bash
systemctl list-timers fmp-auto-deploy.timer
journalctl -u fmp-auto-deploy.service --since today
cat ~/backups/status/deploy.json
scripts/auto-deploy.sh --force      # deploy now, even inside the backup window
```

Turn it off: `sudo systemctl disable --now fmp-auto-deploy.timer`.

### GitHub access from the VM

The repo is private and the timer has no terminal, so `git fetch` must work without a
password. `scripts/setup-auto-deploy.sh` checks this. If it fails, give the VM a read-only
deploy key:

```bash
ssh-keygen -t ed25519 -N "" -f ~/.ssh/fmp_deploy -C "oci-vm deploy (read-only)"
cat ~/.ssh/fmp_deploy.pub
```

Add that public key in GitHub → the repo → Settings → Deploy keys → Add deploy key, with
"Allow write access" left off. Then:

```bash
cat >> ~/.ssh/config <<'EOF'
Host github-fmp
  HostName github.com
  User git
  IdentityFile ~/.ssh/fmp_deploy
  IdentitiesOnly yes
EOF
cd ~/family-meal-planner
git remote set-url origin git@github-fmp:jaross07/family-meal-planner.git
git fetch origin main               # answer "yes" to the host key once
```

## Series tracker (first install)

PLAN_V3 Session 6. The tracker is the `series-tracker` service: one container with the API,
the scheduler and the built web UI, on `127.0.0.1:8790` and at `https://books.nobleshrew.com`
through the Cloudflare tunnel. Its data is `series-tracker/data/` (SQLite `tracker.db`,
nightly snapshots in `backups/`, cached covers). The container runs as ubuntu (uid 1000), so
`scripts/backup.sh` can read the snapshots.

1. **Put the VM checkout on `main`, up to date:**

   ```bash
   cd ~/family-meal-planner
   git status                       # should be clean, on main
   git switch main && git pull --ff-only
   ```

2. **Add the tracker's keys to `.env`.** Copy these lines from the laptop's
   `F:\family-meal-planner\.env`: `ABS_URL`, `ABS_API_TOKEN`, `ABS_LIBRARY_ID`,
   `HARDCOVER_API_KEY`, `GOOGLE_BOOKS_API_KEY`, `ABS_COMMUNITY_AUTH`, and for Usenet
   `PROWLARR_URL`, `PROWLARR_API_KEY`, `SABNZBD_URL`, `SABNZBD_API_KEY` (and
   `SABNZBD_CATEGORY` if the audiobooks category has another name). Add `CF_ACCESS_AUD`,
   the Application Audience tag of the "series tracker" Access application (Zero Trust →
   Access → Applications → series tracker → Overview). Leave the generated secrets
   (`CALENDAR_TOKEN`, `SETTINGS_ENCRYPTION_KEY`, `API_WRITE_SECRET`) and
   `CF_ACCESS_TEAM_DOMAIN` (`https://old-violet-0b7d.cloudflareaccess.com`, the Zero Trust
   team domain) to the setup script.

3. **Build and start it:**

   ```bash
   scripts/setup-series-tracker.sh
   ```

   It fills in the missing secrets (never replacing one that is set), lists keys you still
   need, creates `series-tracker/data` and `~/backups/status` as ubuntu, then builds and starts
   the container and waits for `/api/health`. The first build takes a few minutes (npm and pip).
   On a fresh database the first ABS sync starts one minute after startup and the first
   catalog sync after 30 minutes; the lists fill in over the following hours.

4. **Cloudflare** (Zero Trust and the tunnel are managed in the dashboard):
   - Tunnel `oci-family-planner` → Public hostname `books.nobleshrew.com` →
     `http://series-tracker:8790`.
   - Access application "series tracker" on `books.nobleshrew.com` with the reusable
     "Family access" policy. Inside it the tracker has its own sign-in page (Phase 1.5): people
     sign in with their Audiobookshelf username and password, checked against `ABS_URL`. Any ABS
     `root`, `admin` or `user` account may sign in (`LOGIN_ALLOWED_TYPES`; guests can't); set
     `LOGIN_ALLOWED_USERS` in `.env` to a comma list of ABS usernames to narrow it. A sign-in
     lasts `LOGIN_SESSION_DAYS` (default 30, at most 365). Hygiene and Settings are
     for ABS root/admin accounts only. `LOGIN_REQUIRED=false` goes back to Access only,
     with writes checked against the Access audience tag (`CF_ACCESS_AUD`).
   - Access application "series tracker calendar" on `books.nobleshrew.com/calendar/` with the
     reusable "Bypass" policy, because calendar apps can't sign in. The feed URL carries
     `CALENDAR_TOKEN`; anything else under `/calendar/` is a 404.

5. **Calendar:** in the tracker, Upcoming → Add to Calendar asks for `CALENDAR_TOKEN` once
   (`grep CALENDAR_TOKEN ~/family-meal-planner/.env`). The feed is
   `https://books.nobleshrew.com/calendar/<token>.ics`.

## Restore check for the tracker

The nightly backup copies the newest tracker snapshot (`tracker-YYYYMMDD.db`, written at
03:00) and the Sunday drill runs `integrity_check` on it. To prove a snapshot really starts the
app, without touching the live tracker:

```bash
cd ~/family-meal-planner
mkdir -p /tmp/tracker-restore && cp "$(ls -1t series-tracker/data/backups/tracker-*.db | head -n1)" /tmp/tracker-restore/tracker.db
docker run --rm -d --name tracker-restore -p 127.0.0.1:18790:8790 -v /tmp/tracker-restore:/data \
  "$(docker compose images -q series-tracker)"
sleep 10
curl -fsS http://127.0.0.1:18790/api/health && curl -fsS http://127.0.0.1:18790/api/dashboard/stats
docker stop tracker-restore && rm -rf /tmp/tracker-restore
```

The scratch copy has no API keys, so its scheduled syncs fail harmlessly; it is stopped right
after the check. A real restore is `scripts/restore.sh DATE tracker` (see BACKUP.md).

## Manual deploy

Without the timer, or to deploy right now:

```bash
cd ~/family-meal-planner && git pull --ff-only && docker compose up -d --build --remove-orphans
```

## MyAnonamouse search

Optional, off until a session is saved. The tracker then looks for missing audiobooks through the
site's Torrent Search (JSON) endpoint, the only address it can call. Results are links for
Audiobookshelf admins; it never downloads anything.

1. On the VM, get the address the site will see: `curl -4 https://www.myanonamouse.net/json/jsonIp.php`
   (one of the site's allowed endpoints).
2. On MyAnonamouse, Preferences → Security → Create session, with that IP, "IP" locked, and
   "Allow Session to set Dynamic Seedbox" on No. Make a new session for
   the tracker; never reuse Prowlarr's or the seedbox's, because each is tied to its own IP.
3. In the tracker, Settings → Keys → `MAM_ID`: paste the session's value and press Test & Save. The
   test is one small search sent from the VM. If the site replaces the cookie later, the tracker
   saves the new one itself.

| What | When | Load |
| ---- | ---- | ---- |
| New uploads, matched against the missing books | daily 06:25 Pacific | 1 to 5 requests |
| Slow search of every missing book, once in `MAM_PASS_DAYS` (28) | every half hour | about 50 a day for 1,400 books |
| Check now, from a book | when an admin asks | 1 request, at most once in 6 hours per book |

Requests go one at a time, at least 10 seconds apart, and never more than `MAM_SEARCHES_PER_DAY`
(100) in 24 hours. Any error pauses all of it: 24 hours when the session is refused, 12 hours when
the site says to slow down, otherwise 25 minutes, then 1, 3, 6 and 12 hours for each further failure
in a row (a single search the site can't answer only skips that book for a week). Saving a new
`MAM_ID` ends the pause after a refusal, but not the others, and Test & Save waits for those too.

The search turns itself off after 6 failed requests in 48 hours, or 2 when the site refused the
session or said to slow down. Key tests don't count. Nor does a book search that the site was up for
but couldn't answer, once another search works; those books are just tried again a week later. It stays off, also after a restart, until an
admin looks at the errors and presses Turn back on in Settings → Jobs & backups. Saving a new key
doesn't turn it back on.

The health
bar shows admins the last answer; it never asks the site itself. Settings → Jobs & backups lists the
errors of the last 90 days, and they are in the container's log too. A look at new uploads that
fails is made up by the next one, up to a week back. After a long outage, uploads
beyond the first 500 are read over the next mornings. To turn it off, clear `MAM_ID` in Settings
(and in `.env`, if it is set there).
