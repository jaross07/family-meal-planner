# Backups and restore

Nightly, `scripts/backup.sh` dumps the stack into `~/backups/YYYY-MM-DD/` on the
VM and copies that folder to a Cloudflare R2 bucket with rclone. Every Sunday,
`scripts/restore.sh --drill` loads the newest backup into throwaway containers
to prove it restores. Nothing in the drill touches live data.

The Whatbox seedbox's app settings are backed up separately, also from the
VM to R2: see [SEEDBOX_BACKUP.md](SEEDBOX_BACKUP.md).

Both also get a second, independent copy in Backblaze B2: see
[B2_COPY.md](B2_COPY.md).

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
name, and only after that night's copy has been verified. A run that fails
removes its unfinished `.partial` folder; one that was killed leaves it for the
next night's run to clear.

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

## Size limits

After each copy the script adds up what is in R2 and:

- past `OFFSITE_WARN_GB` (default 4) records a warning;
- if tonight's copy would push it past `OFFSITE_MAX_GB` (default 8), deletes the
  oldest R2 nights first, never going below `OFFSITE_MIN_KEEP` (default 7)
  nights, and records a warning saying so;
- if even that is not enough, deletes nothing, skips the R2 copy, keeps the
  local one, and records a failure.

Warnings and failures show up in the status files below and in the journal as
`ALERT:` lines.

## Status files

Each run writes a small JSON file to `STATUS_DIR` (default
`~/backups/status/`), replaced atomically:

- `backup.json`, written by every nightly backup
- `drill.json`, written by every `restore.sh --drill`
- `deploy.json`, written by `scripts/auto-deploy.sh` when it deploys or a deploy fails
  ([DEPLOY.md](DEPLOY.md)); same format, `kind` `deploy`, `stamp` the commit, no age limit
- `seedbox.json` and `seedbox-drill.json` ([SEEDBOX_BACKUP.md](SEEDBOX_BACKUP.md)), and
  `audiobooks.json` and `audiobooks-verify.json` ([AUDIOBOOK_BACKUP.md](AUDIOBOOK_BACKUP.md)):
  same format with a few extra fields each
- `b2-copy.json` ([B2_COPY.md](B2_COPY.md)): same format, `offsite` but no `local`

The series tracker reads these and shows backup health. Format (schema 1):

```jsonc
{
  "schema": 1,
  "kind": "backup",                     // or "drill"
  "status": "ok",                       // "ok" | "warning" | "failed"
  "message": "Backup completed.",       // one line for people
  "alerts": [],                         // warning/failure details, newest run only
  "started_at": "2026-12-20T11:15:02Z", // UTC
  "finished_at": "2026-12-20T11:15:11Z",
  "last_success_at": "2026-12-20T11:15:11Z", // kept across failed runs
  "stamp": "2026-12-20",                // backup folder (drill: the one tested)
  "host": "family-planner-vnic",
  "local":   { "path": "/home/ubuntu/backups/2026-12-20", "bytes": 46137344 },   // backup only
  "offsite": { "dest": "r2:fmp-backups/family-meal-planner",
               "status": "ok",          // "ok" | "skipped" | "failed" | "disabled"
               "total_bytes": 1342177280, "warn_bytes": 4000000000,
               "max_bytes": 8000000000, "pruned_for_cap": [] }                    // backup only
}
```

How a reader should judge it:

- **red** if `status` is `failed`, or `backup.json` `finished_at` is more than
  36 hours old (a missed night), or `drill.json` is more than 8 days old;
- **amber** if `status` is `warning`;
- otherwise **green**.

A missing file means that job has never run since this was installed.

To read it from a container, mount the folder read-only, for example
`- /home/ubuntu/backups/status:/backup-status:ro`. Mount the folder, not the
file: the file is replaced on each run, and a single-file bind mount would
keep showing the old one.

## Checking on it

```bash
systemctl list-timers 'fmp-backup*'         # next and last runs
journalctl -u fmp-backup.service --since today
ls ~/backups
cat ~/backups/status/*.json                 # what the tracker shows
rclone lsd r2:fmp-backups/family-meal-planner
```

## Restore

Every restore first checks `SHA256SUMS`. If the day's folder is not in
`~/backups`, it is downloaded from `OFFSITE_DEST` first, into a folder ending in
`.partial` that gets the day's name only once its checksums match. If it says a
folder already in `~/backups` is damaged or incomplete, move that folder away
and run it again to download a fresh copy.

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
