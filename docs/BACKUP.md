# Backups and restore

Nightly, `scripts/backup.sh` dumps the stack into `~/backups/YYYY-MM-DD/` on the
VM and copies that folder to a Cloudflare R2 bucket with rclone. Every Sunday,
`scripts/restore.sh --drill` loads the newest backup into throwaway containers
to prove it restores. Nothing in the drill touches live data.

| What | File in each day's folder |
| --- | --- |
| Mealie Postgres | `mealie-db.sql.gz` |
| Planner Postgres | `planner-db.sql.gz` |
| Mealie data volume (recipe images, assets) | `mealie-data.tar.gz` |
| Newest series-tracker snapshot, once that service exists | `tracker-YYYYMMDD.db` |
| Checksums of the above | `SHA256SUMS` |

Retention: 14 days on the VM (`RETENTION_DAYS`), 30 days in R2
(`OFFSITE_RETENTION_DAYS`). R2 is free up to 10 GB, so check
`du -sh ~/backups/*` once and lower the R2 retention if 30 nights would pass
that. R2 folders are pruned by the date in their
name, and only after that night's copy has been verified.

**Not backed up:** `.env` (DB passwords, Cloudflare tunnel token, API keys).
Keep a copy in your password manager. A restore onto a new VM needs it.

## One-time setup on the VM

1. **Install rclone and the timers.**

   ```bash
   cd ~/family-meal-planner && git pull
   ./scripts/setup-backup-timer.sh
   ```

   This installs rclone from apt if it is missing, writes
   `/etc/default/fmp-backup` from `infra/fmp-backup.env.example`, and enables
   `fmp-backup.timer` (daily 03:15) and `fmp-backup-drill.timer` (Sundays 04:30).
   The times are Pacific (set in the timer files), whatever the VM's clock is.

2. **Make an R2 bucket and key** in the Cloudflare dashboard:
   - R2 Object Storage → **Create bucket**, name `fmp-backups`, location Automatic.
   - R2 Object Storage → **Manage API tokens** → **Create API token**:
     permission **Object Read & Write**, applied to the `fmp-backups` bucket
     only, TTL forever. Copy the **Access Key ID**, **Secret Access Key** and
     the **S3 endpoint** (`https://<account-id>.r2.cloudflarestorage.com`).
     The secret is shown once.

   Why R2 and not Google Drive: Drive needs an OAuth sign-in, and rclone's
   shared Google app hits sign-in rate limits while a personal app left in
   "Testing" expires every 7 days. An R2 key never expires.

3. **Create the rclone remote** on the VM (one line; a leading space keeps it
   out of bash history):

   ```bash
    rclone config create r2 s3 provider=Cloudflare \
     access_key_id=KEY_ID secret_access_key=SECRET \
     endpoint=https://ACCOUNT_ID.r2.cloudflarestorage.com \
     acl=private no_check_bucket=true
   rclone lsd r2:fmp-backups && echo OK
   ```

   `no_check_bucket=true` is needed because the token is scoped to one bucket
   and cannot create buckets. `/etc/default/fmp-backup` already has
   `OFFSITE_DEST=r2:fmp-backups/family-meal-planner`; if your copy says
   `gdrive:...` (made before this change), edit it.

4. **Run it once by hand and read the log.**

   ```bash
   sudo systemctl start fmp-backup.service
   journalctl -u fmp-backup.service -n 50
   rclone ls r2:fmp-backups/family-meal-planner
   sudo systemctl start fmp-backup-drill.service
   journalctl -u fmp-backup-drill.service -n 30
   ```

### Optional

- **Encrypt in R2.** Create an rclone `crypt` remote (for example
  `r2-crypt`) wrapping `r2:fmp-backups/family-meal-planner`, then set
  `OFFSITE_DEST=r2-crypt:` and `OFFSITE_CHECK=cryptcheck`. Store the crypt
  passwords in your password manager: without them the R2 copy is useless.
- **Get told when it fails.** Make a free check at healthchecks.io (daily,
  grace 2 hours) and set `HEALTHCHECK_URL` to its ping URL. The script pings
  `/start`, then the URL on success or `/fail` on any error.

## Size limits and alerts

After each copy the script adds up what is in R2 and:

- past `OFFSITE_WARN_GB` (default 4) sends a warning;
- if tonight's copy would push it past `OFFSITE_MAX_GB` (default 8), deletes the
  oldest R2 nights first, never going below `OFFSITE_MIN_KEEP` (default 7)
  nights, and tells you it did;
- if even that is not enough, deletes nothing, skips the R2 copy, keeps the
  local one, and alerts. The run counts as failed.

Alerts go to your phone through [ntfy](https://ntfy.sh), free with no account:

1. Install the ntfy app and subscribe to a topic with a hard-to-guess name,
   such as `fmp-backup-` plus a few random words. Anyone who knows the name can
   read it, so make it long; alerts carry sizes and dates, nothing secret.
2. In `/etc/default/fmp-backup` set `NOTIFY_URL=https://ntfy.sh/<your-topic>`.
3. Test: `curl -d "test from the VM" https://ntfy.sh/<your-topic>`

Backup failures and failed Sunday restore drills alert the same way. Without
`NOTIFY_URL` the alerts still land in the journal as `ALERT:` lines.

## Checking on it

```bash
systemctl list-timers 'fmp-backup*'         # next and last runs
journalctl -u fmp-backup.service --since today
ls ~/backups
rclone lsd r2:fmp-backups/family-meal-planner
```

## Restore

Every restore first checks `SHA256SUMS`. If the day's folder is not in
`~/backups`, it is downloaded from `OFFSITE_DEST` first.

**Test a backup without touching anything:**

```bash
set -a; . /etc/default/fmp-backup; set +a
./scripts/restore.sh --drill               # newest backup
./scripts/restore.sh --drill 2026-12-18    # a given day
```

**Restore into the live stack** (asks you to type `restore` unless `--yes`):

```bash
set -a; . /etc/default/fmp-backup; set +a
./scripts/restore.sh 2026-12-18                  # everything in that backup
./scripts/restore.sh 2026-12-18 mealie-db mealie-data   # only some parts
```

Parts: `mealie-db`, `planner-db`, `mealie-data`, `tracker`.
For each part it stops the app that uses it (mealie, planner,
series-tracker), drops and recreates the database or empties the volume or
folder, loads the backup, and starts the apps again, even if a step failed.

Restore `mealie-db` and `mealie-data` together from the same day, since the
database points at image files in the volume.

After a planner-db restore, the planner runs its Alembic migrations on start
as usual, so an older dump is brought up to the current schema.

### Rebuild on a new VM

1. Install Docker, clone the repo to `~/family-meal-planner`, put `.env` back.
2. `docker compose up -d mealie-db planner-db` so the databases and volumes exist.
3. Run steps 1 to 3 of the one-time setup above.
4. `./scripts/restore.sh --yes <latest date>`
5. `docker compose up -d` and check meals., planner. and the Family Hub page.

### Without the scripts (laptop or by hand)

Download a day's folder (`rclone copy r2:fmp-backups/family-meal-planner/DATE .`, or from the R2 dashboard), then:

```bash
sha256sum -c SHA256SUMS
gunzip -c mealie-db.sql.gz | docker compose exec -T mealie-db psql -U mealie -d mealie
gunzip -c planner-db.sql.gz | docker compose exec -T planner-db psql -U planner -d planner
docker run --rm -v family-meal-planner_mealie-data:/data -v "$PWD":/b alpine tar xzf /b/mealie-data.tar.gz -C /data
```

Load the dumps into empty databases; the dumps have no owners or grants, so
any role can load them.

## Tested

On 2026-12-19, in a scratch copy of the compose stack (same service and
volume names, Postgres 16), with a local folder standing in for the off-site remote:
backup wrote every file and copied and verified them; off-site pruning
removed only date folders past 30 days; a backup with mealie-db stopped
failed loudly, pinged `/fail`, and shipped nothing; the drill restored both
dumps and checked the archives and the tracker snapshot; a live restore
after deleting recipes, dropping a planner table and wiping the Mealie volume
brought everything back, fetching the folder from the off-site side because
the local copy was gone. The real R2 leg is checked by step 4 of
the one-time setup.
