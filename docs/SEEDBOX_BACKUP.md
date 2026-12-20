# Seedbox backup (Whatbox)

The Whatbox seedbox keeps no backups of its own: if its disk fails, everything
on it is gone. Every night the VM pulls the seedbox apps' settings and
databases over ssh and stores them in R2 with [restic](https://restic.net),
next to the VM's own backups (docs/BACKUP.md). Nothing is installed or stored
on the seedbox, and the R2 key stays on the VM.

| What | How |
| --- | --- |
| Jellyfin, Audiobookshelf, Seerr, Sonarr, Radarr, Prowlarr, qBittorrent, SABnzbd, Syncthing, Libation, `~/Scripts`, `~/bin`, `~/cron` | settings files, rsynced; list in `infra/seedbox/paths.txt` |
| Their SQLite databases | copied with SQLite's online backup API while the apps run, so the copy is consistent |
| Crontab | `crontab -l` |
| Every file under `~/media` | a list of size + path (`media-files.tsv`), plus a per-folder summary |

**Left out** (`infra/seedbox/exclude.txt`): caches, logs, transcodes, cover art
and artwork the apps download again (Jellyfin `data/metadata`, *arr
`MediaCover`), the apps' own backup zips (we take our own database copies),
Seerr's app code and `node_modules`, Sonarr/Radarr
`logs.db`. Emby (`~/EmbyNET`) is not backed up: it is being retired in
favour of Jellyfin.

**Media is not in this backup.** Video (about 11 TB) and podcasts can be
downloaded again; `media-files.tsv` says exactly what was there. Audiobooks
get their own backup to Backblaze B2 in phase 2 (planned, below).

restic encrypts everything and only uploads what changed, so 14 daily + 8
weekly + 6 monthly snapshots cost little more than one. After each run it
re-downloads and verifies 5% of the stored data. Each Sunday a drill restores
the newest snapshot to a temp folder on the VM and checks every database.

| Timer | When (Pacific) | Status file |
| --- | --- | --- |
| `fmp-seedbox-backup.timer` | daily 04:00 | `~/backups/status/seedbox.json` |
| `fmp-seedbox-drill.timer` | Sundays 05:00 | `~/backups/status/seedbox-drill.json` |

## One-time setup on the VM

Needs the `r2` rclone remote from docs/BACKUP.md (already there).

1. **Run the setup script**, in an ssh session to the VM:

   ```bash
   cd ~/family-meal-planner && git pull
   ./scripts/setup-seedbox-backup.sh
   ```

   It installs rsync and restic (0.16 or newer, from GitHub if apt's is
   older), writes `/etc/default/fmp-seedbox-backup`, makes an ssh key
   `~/.ssh/whatbox_backup` and adds it to Whatbox (**asks for your Whatbox
   password once**), creates the restic repository
   `r2:fmp-backups/seedbox`, and enables both timers.

   restic talks to R2 with its own S3 client, because R2 rejects uploads
   through rclone's restic bridge (`NotImplemented` errors). The script
   copies the R2 endpoint and key from the `r2` rclone remote into
   `~/.config/fmp/seedbox-restic.env` (readable only by ubuntu). If the
   remote's key ever changes, re-run the setup script to refresh it. Re-running
   it is safe; it also clears a half-created repository left by a failed
   earlier attempt (only when that repository has no key yet).

2. **Save the restic password** it prints in your password manager. It is also
   in `~/.config/fmp/seedbox-restic.pass` on the VM, but if the VM is lost,
   the backups cannot be read without it.

3. **Run it once by hand** and read the log:

   ```bash
   sudo systemctl start fmp-seedbox-backup.service
   journalctl -u fmp-seedbox-backup.service -n 60
   cat ~/backups/status/seedbox.json
   sudo systemctl start fmp-seedbox-drill.service
   journalctl -u fmp-seedbox-drill.service -n 40
   ```

   The log lists every database copied and every configured path that does
   not exist on the seedbox (those are skipped, not errors).

## Status files

`seedbox.json` and `seedbox-drill.json` use the same format as `backup.json`
and `drill.json` (docs/BACKUP.md, "Status files"), with `kind` `seedbox` or
`seedbox-drill`. `seedbox.json` also has:

```jsonc
"offsite": { "dest": "rclone:r2:fmp-backups/seedbox", "status": "ok",
             "total_bytes": 412000000,      // size of the seedbox repository
             "warn_bytes": 3000000000, "max_bytes": null, "pruned_for_cap": [] },
"seedbox": { "databases": 9,                // databases copied tonight
             "media_files": 48210, "media_bytes": 12400000000000,
             "bucket_bytes": 1890000000,    // whole R2 bucket, VM backups included
             "snapshot": "…" }              // restic snapshot id
```

Judge them like the VM ones: red if `failed`, or `seedbox.json` is more than
36 hours old, or `seedbox-drill.json` more than 8 days old; amber if
`warning`. Warnings include: a database that could not be copied tonight
(older nights still have it), the seedbox repository past `SEEDBOX_WARN_GB`
(3 GB), or the whole bucket past `BUCKET_WARN_GB` (9 GB of the 10 GB free).

## Checking on it

```bash
systemctl list-timers 'fmp-seedbox*'
journalctl -u fmp-seedbox-backup.service --since today
set -a; . /etc/default/fmp-seedbox-backup; . ~/.config/fmp/seedbox-restic.env; set +a
./scripts/seedbox-restore.sh list            # snapshots in R2
restic stats latest --mode raw-data          # what one night holds
du -sh ~/seedbox-mirror/*/.[!.]* ~/seedbox-mirror/*/* | sort -h | tail   # biggest parts
```

To back up another folder, add it to `infra/seedbox/paths.txt`; to drop
something big, add a pattern to `infra/seedbox/exclude.txt`. Both are read on
each run.

## Restore

Restoring never writes to the seedbox by itself. First get the files onto
the VM:

```bash
set -a; . /etc/default/fmp-seedbox-backup; . ~/.config/fmp/seedbox-restic.env; set +a
./scripts/seedbox-restore.sh list                     # pick a snapshot, or use latest
./scripts/seedbox-restore.sh latest ~/seedbox-restore/latest
```

That folder holds `files/` (settings, same paths as under the seedbox home),
`databases/` (the database copies, same paths) and `extra/` (crontab, media
list).

Then, for each app to put back, **stop the app on the seedbox**, push its
settings and then its databases over the top, delete any leftover `-wal` and
`-shm` files next to the restored databases, and start the app. For example,
Sonarr (stop it from the Whatbox control panel first):

```bash
R=~/seedbox-restore/latest
H=luckycap33@ranger.whatbox.ca
SSH="ssh -i ~/.ssh/whatbox_backup"
rsync -a -e "$SSH" "$R/files/.config/Sonarr/"     "$H:.config/Sonarr/"
rsync -a -e "$SSH" "$R/databases/.config/Sonarr/" "$H:.config/Sonarr/"
$SSH $H 'rm -f ~/.config/Sonarr/*.db-wal ~/.config/Sonarr/*.db-shm'
```

Same pattern for the others; the paths are in `infra/seedbox/paths.txt`.
How each app is stopped on Whatbox:

- Jellyfin, Sonarr, Radarr, Prowlarr, qBittorrent, SABnzbd: Whatbox control panel.
- Audiobookshelf: `cd ~/audiobookshelf_pure && podman-compose down` (and `up -d` after).
- Seerr: `pkill -f seerr/dist/index.js` (cron restarts it within 5 minutes,
  so restore promptly or comment out its crontab line while you work).

Add `--delete` to the first rsync only to make the seedbox folder match the
backup exactly, which also removes files the backup left out on purpose
(caches, cover art). Usually leave it off.

### Rebuild a lost seedbox

1. Reinstall the apps on the new box (Whatbox control panel, plus
   `~/audiobookshelf_pure` and `~/seerr` as in the MediaServer repo),
   start each once, then stop them.
2. Add the backup key: `ssh-copy-id -i ~/.ssh/whatbox_backup.pub luckycap33@<new host>`
   from the VM, and update `SEEDBOX_HOST` in `/etc/default/fmp-seedbox-backup`.
3. Restore every app as above, then `crontab extra/crontab.txt` on the seedbox.
4. Download media again. `extra/media-files.tsv` lists every file that was
   there; Sonarr and Radarr, once restored, know their whole library and can
   search for everything that is missing.

## Phase 2 (planned, not built): audiobooks to Backblaze B2

Decided 2026-12-20: back up `~/media/Audiobooks` (about 1.3 TB) to B2; not
podcasts, not video. Waiting on Justin to open the B2 account.

- **Cost:** about $9 a month at $6.95/TB, growing with the library. Upload is
  free, and a full restore fits in B2's free download allowance (3x stored).
- **Who runs it:** the VM, like the settings backup. `rclone sync` reads the
  seedbox over sftp (the same `whatbox_backup` key) and streams to B2, so
  nothing is staged on either disk and the B2 key never sits on the shared
  seedbox. The first copy (1.3 TB) uses about 13% of the VM's free 10 TB a
  month of outbound traffic; nightly runs after that only send new books.
- **Encrypted:** through an rclone `crypt` remote, so B2 only sees scrambled
  names and contents. Both crypt passwords go in the password manager.
- **Protection against mistakes on the seedbox:** B2 keeps old versions. A
  bucket lifecycle rule keeps deleted or replaced files for 30 days, so a
  bad organizer run or an accidental delete can be undone. `--max-delete`
  stops a night that would remove more than a few dozen files and raises an
  alert instead.
- **Key:** a B2 application key limited to this one bucket.
- **Schedule and status:** nightly after the settings backup, writing
  `~/backups/status/audiobooks.json` (same format) for the tracker; a monthly
  check re-reads a sample of files from B2 and compares checksums.
- **Restore:** `rclone copy` back to `~/media/Audiobooks` (whole library or one
  author), or to Justin's PC if the seedbox is gone, then rescan in
  Audiobookshelf. The ABS database from the settings backup keeps progress,
  bookmarks and collections.

To start phase 2, Justin creates the B2 account and a private bucket (for
example `nobleshrew-audiobooks`); everything else is scripted.

## Tested

On 2026-12-20, against a local stand-in seedbox (a second user over ssh on
localhost, with the same folder layout, WAL-mode databases and a process
writing to one database throughout), and a local folder standing in for R2:
the excludes dropped caches, cover art, logs, the apps' own backup zips,
and Seerr's app code; the database being written to
came across with its uncheckpointed WAL rows and passed `integrity_check`; a
damaged database was reported as a warning while everything else was saved;
an unreachable seedbox and a missing repository each failed with a clear
message and kept `last_success_at`; the temp folder on the seedbox was
removed every time; the drill and a full restore both worked. The real
Whatbox and R2 legs are checked by setup step 3.
