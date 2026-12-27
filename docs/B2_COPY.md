# Second copy of the small backups (Backblaze B2)

The VM backup ([BACKUP.md](BACKUP.md)) and the seedbox settings backup
([SEEDBOX_BACKUP.md](SEEDBOX_BACKUP.md)) go to Cloudflare R2. Every night at
05:00 Pacific, `scripts/b2-copy.sh` puts the same data in Backblaze B2 as well,
so losing the Cloudflare account or a damaged R2 backup doesn't lose both.

| What | From | restic tag |
| --- | --- | --- |
| Newest night of the VM backup: meal planner, Mealie, series tracker | `~/backups/YYYY-MM-DD` | `vm` |
| Seedbox app settings, databases, crontab, media file list | `~/seedbox-mirror` | `seedbox` |

It reads the VM's disk, never R2. It is stored with restic, encrypted, in the
private bucket `vmConfigsBackup`, folder `restic`. The key only opens that
bucket, not the audiobook one. Movies, TV and `.env` are not in it.

Kept, for each of the two: 30 daily, 8 weekly and 12 monthly snapshots. Each run
also verifies 5% of the stored data, then downloads the VM night again and checks it
against its checksums.

**One limit:** if R2 can't be reached, the seedbox backup stops before it pulls
new settings, so this copy keeps getting the last settings pulled. The VM
backup is written to disk first, so its copy here stays current. The tracker
shows the seedbox backup red when that happens.

## One-time setup

1. **Bucket:** `vmConfigsBackup`, private (made 2026-12-27). In the B2 web page, open its
   **Lifecycle Settings** and pick **Keep prior versions for** 30 days. On "Keep all
   versions", old backups would never really be deleted.
2. **Key:** Application Keys → **Add a New Application Key**. Allow access to
   `vmConfigsBackup` only, **Read and Write**, no file name prefix, no duration. Save the keyID and
   applicationKey in the password manager (the applicationKey is shown once).
3. **Run the setup script** in an ssh session to the VM, after this is merged:

   ```bash
   cd ~/family-meal-planner && git pull
   ./scripts/setup-b2-copy.sh
   ```

   It asks for the keyID and applicationKey, checks the key and the bucket's
   settings, creates the repository and turns on the timer. The repository uses the
   seedbox backup's restic password, already in the password manager, so there
   is no new password to save. Re-running it is safe.
4. **Run it once by hand:**

   ```bash
   sudo systemctl start fmp-b2-backup.service
   journalctl -u fmp-b2-backup.service -n 60
   cat ~/backups/status/b2-copy.json
   ```

This uses restic's own B2 connection rather than B2's S3 one, because
Backblaze's S3 API doesn't allow capital letters in bucket names.

## Status

`~/backups/status/b2-copy.json`, same format as the others (BACKUP.md, "Status
files"), shown in the tracker under Settings. Red: a run failed or is more than
36 hours old. Amber: one of the two was missing or damaged on the VM (the other
was still copied), or the repository passed `B2_COPY_WARN_GB` (10 GB).
Settings are in `/etc/default/fmp-b2-copy`.

## Restore

```bash
cd ~/family-meal-planner
set -a; . /etc/default/fmp-b2-copy; set +a
./scripts/b2-copy-restore.sh list
```

**Meal planner, Mealie, tracker:** put the night back in `~/backups`, then
restore it as in BACKUP.md:

```bash
./scripts/b2-copy-restore.sh vm 2026-12-27     # no date = the newest
./scripts/restore.sh --drill 2026-12-27        # test it
./scripts/restore.sh 2026-12-27                # load it into the live stack
```

**Seedbox settings:** `./scripts/b2-copy-restore.sh seedbox` writes them to
`~/seedbox-restore/b2-latest`; then follow SEEDBOX_BACKUP.md, "Restore".

**The VM is gone:** on any computer with restic, with the key and password from
the password manager:

```bash
export B2_ACCOUNT_ID=<keyID> B2_ACCOUNT_KEY=<applicationKey>
restic -r b2:vmConfigsBackup:restic snapshots                      # asks for the password
restic -r b2:vmConfigsBackup:restic restore latest --tag vm --target ./restored
```

## Tested

On 2026-12-27 with a local folder standing in for B2: a normal run; retention
across several nights; a damaged VM night and a missing seedbox mirror (the
other is still copied, or the run fails if neither is good); waiting for a
running backup; restoring both parts; and damage in the repository being caught. The real B2 leg is checked
by setup steps 3 and 4.
