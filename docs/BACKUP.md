# Backups and restore

Nightly, `scripts/backup.sh` dumps the stack into `~/backups/YYYY-MM-DD/` on the
VM and copies that folder to Google Drive with rclone. Every Sunday,
`scripts/restore.sh --drill` loads the newest backup into throwaway containers
to prove it restores. Nothing in the drill touches live data.

| What | File in each day's folder |
| --- | --- |
| Mealie Postgres | `mealie-db.sql.gz` |
| Planner Postgres | `planner-db.sql.gz` |
| Mealie data volume (recipe images, assets) | `mealie-data.tar.gz` |
| Chaptarr config, without logs | `chaptarr-config.tar.gz` |
| Newest series-tracker snapshot, once that service exists | `tracker-YYYYMMDD.db` |
| Checksums of the above | `SHA256SUMS` |

Retention: 14 days on the VM (`RETENTION_DAYS`), 30 days on Drive
(`OFFSITE_RETENTION_DAYS`). Drive folders are pruned by the date in their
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
   The times are in the VM's time zone (`timedatectl` shows it).

2. **Connect rclone to Google Drive.** The VM has no browser, so do the
   sign-in on your laptop:

   ```bash
   # on the laptop (install rclone first: https://rclone.org/downloads/)
   rclone authorize "drive"
   ```

   It opens a browser, you approve, and it prints a token. On the VM:

   ```bash
   rclone config
   #  n) New remote, name: gdrive, storage: drive
   #  client_id / client_secret: leave blank
   #  scope: 1 (full drive) or 3 (drive.file: only files rclone made)
   #  Edit advanced config: n
   #  Use web browser to authenticate: n   -> paste the token from the laptop
   #  Configure as a Shared Drive: n
   ```

   Leaving client_id blank uses rclone's own verified Google app, so the token
   does not expire after 7 days the way a personal "testing" OAuth app does.

   Check it: `rclone lsd gdrive:`

3. **Point the backup at a Drive folder** in `/etc/default/fmp-backup`:

   ```bash
   OFFSITE_DEST=gdrive:Backups/family-meal-planner
   ```

4. **Run it once by hand and read the log.**

   ```bash
   sudo systemctl start fmp-backup.service
   journalctl -u fmp-backup.service -n 50
   rclone ls gdrive:Backups/family-meal-planner
   sudo systemctl start fmp-backup-drill.service
   journalctl -u fmp-backup-drill.service -n 30
   ```

### Optional

- **Encrypt on Drive.** Create an rclone `crypt` remote (for example
  `gdrive-crypt`) wrapping `gdrive:Backups/family-meal-planner`, then set
  `OFFSITE_DEST=gdrive-crypt:` and `OFFSITE_CHECK=cryptcheck`. Store the crypt
  passwords in your password manager: without them the Drive copy is useless.
- **Get told when it fails.** Make a free check at healthchecks.io (daily,
  grace 2 hours) and set `HEALTHCHECK_URL` to its ping URL. The script pings
  `/start`, then the URL on success or `/fail` on any error.

## Checking on it

```bash
systemctl list-timers 'fmp-backup*'         # next and last runs
journalctl -u fmp-backup.service --since today
ls ~/backups
rclone lsd gdrive:Backups/family-meal-planner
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

Parts: `mealie-db`, `planner-db`, `mealie-data`, `chaptarr-config`, `tracker`.
For each part it stops the app that uses it (mealie, planner, chaptarr,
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

Download a day's folder from Drive, then:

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
volume names, Postgres 16), with a local folder standing in for Drive:
backup wrote all six files and copied and verified them; Drive-side pruning
removed only date folders past 30 days; a backup with mealie-db stopped
failed loudly, pinged `/fail`, and shipped nothing; the drill restored both
dumps and checked the archives and the tracker snapshot; a live restore
after deleting recipes, dropping a planner table and wiping the Mealie volume
brought everything back, fetching the folder from the "Drive" side because
the local copy was gone. The real Google Drive leg is checked by step 4 of
the one-time setup.
