# Audiobook backup (Whatbox → Backblaze B2)

The audiobook library on the Whatbox seedbox (`~/media/Audiobooks`, about
1.3 TB) is backed up every night to a private Backblaze B2 bucket. Podcasts
and video are not: they can be downloaded again (the seedbox settings backup
keeps a list of every media file, see [SEEDBOX_BACKUP.md](SEEDBOX_BACKUP.md)).
The Audiobookshelf database, with listening progress, bookmarks and collections,
is in the settings backup too.

| | |
| --- | --- |
| **Where** | B2 bucket `nobleshrew-audiobooks`, folder `audiobooks`, encrypted |
| **Who runs it** | the VM: `rclone sync` reads the seedbox over sftp and streams each file to B2. Nothing is staged on the seedbox or on the VM's disk, and the B2 key stays on the VM |
| **Encryption** | an rclone `crypt` remote: B2 sees only scrambled file names and contents. The passwords are in the VM's rclone config and in your password manager |
| **Mistakes on the seedbox** | a book deleted or replaced on the seedbox is hidden in B2, not deleted; the bucket's lifecycle rule keeps hidden versions for 30 days |
| **Cost** | about $9 a month for 1.3 TB at $6.95/TB, plus up to 30 days of deleted versions. Uploads are free, and a full restore fits in B2's free download allowance |
| **Schedule** | nightly 05:30 Pacific (`fmp-audiobook-sync.timer`), and a check on the first Sunday of each month at 10:00 (`fmp-audiobook-verify.timer`) |
| **Status** | `~/backups/status/audiobooks.json` and `audiobooks-verify.json`, shown in the series tracker (Settings → System) |

The units are named `sync` and `verify`, not `backup`, on purpose: auto-deploy
waits while any `fmp-*backup*` unit runs, and the first upload runs for most
of each day.

## Safety limits

A run stops, without changing anything in B2, and the tracker shows it red, when:

- the library on the seedbox has fewer than `MIN_FILES` (100) files, or can't
  be listed (folder moved, seedbox down);
- the library has more than `MAX_DROP_PCT` (10%) fewer files than at the last run.

And rclone stops hiding files in B2 after `MAX_DELETE` (50) in one night, then
reports the run as failed. If B2 refuses uploads because the account's storage
cap (Caps & Alerts in the B2 web page) is reached, the run stops and says so;
raise the cap and the next run carries on. A run whose upload makes no
progress for `STALL_MINUTES` (45) is stopped with a warning, and the next night
retries (a single cover image stalled for over an hour on 2026-12-23). Files it already hid can be brought back from B2 for
30 days.

After a **deliberate** big clean-up on the seedbox, run once by hand with the
limits lifted:

```bash
cd ~/family-meal-planner
set -a; . /etc/default/fmp-audiobook-backup; set +a
FORCE=1 MAX_DELETE=1000 ./scripts/audiobook-sync.sh
```

## One-time setup on the VM

Needs the seedbox settings backup to be set up first (it makes the ssh key
`~/.ssh/whatbox_backup` and adds it to Whatbox).

1. **B2 (done 2026-12-21):** a private bucket `nobleshrew-audiobooks`, with
   Lifecycle Settings "Keep prior versions for 30 days", and an application key
   for that bucket only, Read and Write. Its keyID and applicationKey are in
   the password manager.

2. **Run the setup script** in an ssh session to the VM:

   ```bash
   cd ~/family-meal-planner && git pull
   ./scripts/setup-audiobook-backup.sh
   ```

   It asks for the bucket name (Enter keeps `nobleshrew-audiobooks`), the
   keyID and the applicationKey (not shown as you type). It then:
   - writes `/etc/default/fmp-audiobook-backup` (the settings above);
   - adds three rclone remotes: `whatbox-sftp` (the seedbox, with the backup ssh
     key, checking the seedbox's host key), `b2-audiobooks` (B2) and
     `b2-audiobooks-crypt` (encryption, with two new random passwords);
   - checks that the key can read and write the bucket, that the bucket is
     private and that the 30-day lifecycle rule is set;
   - installs and enables both timers.

   Re-running it is safe. It never replaces the crypt passwords (new ones would
   make the existing backup unreadable), and it asks before replacing the B2 key.

3. **Save the block it prints** at the end in the password manager, as one
   secure note: it is the rclone config for `b2-audiobooks` and
   `b2-audiobooks-crypt`, key and encryption passwords included. With it, the
   backup can be restored from any computer even if the VM is gone (see
   "Restore without the VM").

4. **Start the first upload** without waiting for tonight:

   ```bash
   sudo systemctl start --no-block fmp-audiobook-sync.service
   journalctl -u fmp-audiobook-sync.service -f      # Ctrl+C stops watching, not the upload
   ```

   rclone prints a progress summary every 10 minutes. 1.3 TB takes a day or
   more, depending on the speed between Whatbox, the VM and B2. Each run stops
   starting new files after `MAX_DURATION` (20 hours) and reports a warning
   "Not finished"; the next night carries on where it stopped. It uses about
   13% of the VM's free 10 TB a month of outbound traffic. To slow it down, set
   `BWLIMIT` (e.g. `20M`) in `/etc/default/fmp-audiobook-backup`.

5. When `cat ~/backups/status/audiobooks.json` shows `"complete": true`, run the
   check once by hand:

   ```bash
   sudo systemctl start fmp-audiobook-verify.service
   cat ~/backups/status/audiobooks-verify.json
   ```

## Status files

Same format as the others (docs/BACKUP.md, "Status files"), `kind`
`audiobooks` or `audiobooks-verify`.

```jsonc
// audiobooks.json
"offsite": { "dest": "b2-audiobooks-crypt:", "status": "ok",
             "total_bytes": 1310000000000,   // whole bucket, 30 days of hidden versions included
             "warn_bytes": 2000000000000, "max_bytes": null, "pruned_for_cap": [] },
"audiobooks": { "files": 18250, "bytes": 1290000000000,   // the library on the seedbox
                "copied_files": 12, "copied_bytes": 4100000000,
                "deleted_files": 0,                        // hidden in B2 tonight
                "complete": true }                         // false: stopped at MAX_DURATION
// audiobooks-verify.json
"verify": { "files": 20, "bytes": 9800000000, "differences": 0 }
```

Red: a run failed, `audiobooks.json` is more than 36 hours old, or
`audiobooks-verify.json` more than 40 days old. Amber: a warning, which is
"not finished yet" (normal during the first upload), the bucket past
`AUDIOBOOKS_WARN_GB` (2000 GB), or a check skipped because the first upload
hasn't finished.

## The monthly check

Picks 20 random files (at most 15 GB in all) that have been on the seedbox for
at least two days, downloads each from the seedbox and from B2, decrypts the
B2 copy and compares them byte for byte. Nothing is written to disk.

If it reports a damaged file in B2 (`!` in the log), delete that copy so the
next night uploads it again:

```bash
rclone deletefile "b2-audiobooks-crypt:Author/Series/01 Title/file.m4b"
```

## Checking on it

```bash
systemctl list-timers 'fmp-audiobook*'
journalctl -u fmp-audiobook-sync.service --since today
cat ~/backups/status/audiobooks.json
rclone size b2-audiobooks-crypt:                         # what is backed up now
rclone size --b2-versions b2-audiobooks:nobleshrew-audiobooks   # what B2 bills
```

Changing a file's date on the seedbox (not its contents) makes the next run
upload it again: the encrypted copy can't be compared by checksum, so rclone
goes by size and date. Moving or renaming books (the organizer does) uploads
them again under the new name, and the old copy is kept for 30 days.

To leave something out, add a pattern to `infra/seedbox/audiobooks-exclude.txt`.

## Restore

`scripts/audiobook-restore.sh` reads the backup through the crypt remote. It
only copies: it never deletes anything and never overwrites a file that is
already there, so it only fills gaps. Afterwards, rescan the library in
Audiobookshelf.

```bash
cd ~/family-meal-planner
./scripts/audiobook-restore.sh list                          # authors in the backup
./scripts/audiobook-restore.sh list "Brandon Sanderson"      # one author's folders
./scripts/audiobook-restore.sh deleted                       # files backed up in the last 30 days but gone now
./scripts/audiobook-restore.sh deleted 2026-12-20            # ... since that day
./scripts/audiobook-restore.sh --dry-run to-seedbox "Brandon Sanderson"   # what would be copied
./scripts/audiobook-restore.sh to-seedbox "Brandon Sanderson/Mistborn"    # put a series back
./scripts/audiobook-restore.sh to-seedbox all                             # the whole library
./scripts/audiobook-restore.sh to-dir "Brandon Sanderson" ~/restore       # onto the VM (mind free space)
```

**A book deleted or broken by mistake** (within 30 days): use `--at` with a time
before the mistake, so the backup is read as it was then, including files that
were hidden since:

```bash
./scripts/audiobook-restore.sh deleted 2026-12-20                       # find it
./scripts/audiobook-restore.sh --at 2026-12-20 to-seedbox "Author/Series/01 Title"
```

If the broken copy is still on the seedbox, move it aside first, because the
restore doesn't overwrite existing files. Times are UTC; a plain date means
midnight UTC. `--at` relies on B2 keeping old versions, so it only reaches
back 30 days.

**A lost seedbox:** set up the new one and add the backup key
(SEEDBOX_BACKUP.md, "Rebuild a lost seedbox"), update `host`/`user` of the
`whatbox-sftp` remote (`rclone config`), then `to-seedbox all`. 1.3 TB comes
back at the speed of the link, with nothing staged on the VM.

### Restore without the VM

On any computer with [rclone](https://rclone.org/downloads/): run
`rclone config file` to see where its config lives, paste the secure note from
the password manager into that file, then for example:

```bash
rclone lsf b2-audiobooks-crypt:
rclone copy -P "b2-audiobooks-crypt:Brandon Sanderson" "F:\Restore\Brandon Sanderson"
```

## Tested

On 2026-12-21, against a stand-in seedbox (a second user over sftp on
localhost, with an author/series/book layout) and a local folder standing in
for B2 behind the same crypt settings, with rclone 1.60.1 (Ubuntu 24.04's,
the same as the VM's): the first run uploaded everything encrypted and
skipped `.partial` files; three deleted files were hidden on the next run;
a library 22% smaller was refused before anything ran; with that check
forced, `MAX_DELETE=10` stopped after 10 and failed the run; a missing
library folder and an unreachable seedbox each failed with a clear message
and kept `last_success_at`; `MAX_DURATION=3s` ended as a warning with
`complete: false`, and the next run finished the rest; the check skipped
before the first full upload, passed on 20 files, and caught a byte changed
in an encrypted file; `to-seedbox` put a deleted author back and `to-dir`
restored identical files. On 2026-12-23 on the real VM, Whatbox and B2: a
15-minute trial uploaded 56 files (11.7 GB) at about 25 MB/s and listed them by
name; it then hit the account's default storage cap, where rclone kept retrying,
so the script now stops on "cap exceeded" (tested with a stand-in). Not covered by the stand-in, and checked on the
real setup: the B2 key and lifecycle check in the setup script, `--at`
(needs B2's versions), and real upload speed.
