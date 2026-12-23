# Backlog

One list of open items for everything in this project: the apps in this repo,
the Oracle VM they run on, and the Whatbox seedbox (whose scripts live in the
separate MediaServer repo). Each app or system has its own heading, with three
lists under it:

- **Monitor / follow up**: something already built or changed that still needs
  to be checked, such as confirming a new backup's first run worked. When it
  checks out, delete the item.
- **To do**: planned work that has been decided on and is waiting to be done,
  often on something else first (it says what). When it is done, delete it,
  or move it to Monitor / follow up if it needs checking afterwards.
- **Enhancements / ideas**: things being considered but not decided. If one
  is decided, move it to To do. If it is dropped, delete it.

Write each item so it makes sense on its own: what, why, and where the
details are (doc, PR or file). Add a date when the item came up. Leave a list
empty with "Nothing yet." rather than removing the heading.

## Seedbox backup (Whatbox settings to R2)

Docs: [docs/SEEDBOX_BACKUP.md](docs/SEEDBOX_BACKUP.md). Built in PRs 8 and 9,
set up on the VM 2026-12-20.

### Monitor / follow up

- **Confirm the first real backup and drill passed.** So far only tested
  against stand-ins. On the VM: `cat ~/backups/status/seedbox.json` and
  `seedbox-drill.json` should show `"status": "ok"`, or check the backup
  status in the series tracker once it is deployed. (2026-12-20)
- **Check the size in R2 after the first run.** Expected 1 to 2 GB (my
  estimate; Jellyfin's 5.1 GB `data` folder could not be split into database
  and artwork). Warns at 3 GB for the seedbox repository and 9 GB for the
  whole bucket. If it is bigger than expected, look at
  `restic stats latest --mode raw-data` and add excludes in
  `infra/seedbox/exclude.txt`. (2026-12-20)

### To do

- **Delete the old manual ABS backups on the seedbox** once the first backup
  is confirmed: `~/abs_backup.tar.gz` and `~/abs_backup_2026-12-07_2315.tar.gz`
  (3.7 GB together). (2026-12-20)

### Enhancements / ideas

- **Lower the VM backup's R2 cap.** The VM backup may use up to
  `OFFSITE_MAX_GB=8` in the same bucket the seedbox backup now shares, and
  the R2 free tier is 10 GB for the whole bucket. Something like 6 GB would
  keep the two under 10 GB together. (2026-12-20)

## Audiobook backup (Whatbox audiobooks to Backblaze B2)

Docs: [docs/AUDIOBOOK_BACKUP.md](docs/AUDIOBOOK_BACKUP.md). Phase 2 of the
seedbox backup, built 2026-12-21 (PR 20). First full upload done 2026-12-23
(6,510 files, 1,275 GB; 20 random files matched); nightly and monthly timers on. B2 bucket `nobleshrew-audiobooks` and its
key made by Justin 2026-12-21.

### Monitor / follow up

- **Check the B2 bill after the first month.** Expected about $9 a month for
  1.3 TB plus 30 days of deleted versions; the tracker shows the bucket size.
  (2026-12-21)
- **Try a point-in-time restore once on real B2.** Copy a throwaway file into
  `~/media/Audiobooks` on the seedbox, let one nightly run back it up, delete
  it, let the next run hide it, then bring it back with
  `audiobook-restore.sh --at <time before the delete> to-seedbox <its folder>`.
  The stand-in test couldn't cover `--at`. (2026-12-21)

### To do

Nothing yet.

### Enhancements / ideas

Nothing yet.

## Whatbox seedbox (MediaServer repo)

### Monitor / follow up

Nothing yet.

### To do

- **Retire Emby.** Justin is moving to Jellyfin (2026-12-20), and Emby is
  already left out of the seedbox backup. When the move is finished: stop
  Emby, remove the Emby lines from the seedbox crontab (`emby_restart.cron`
  and the Thursday `emby_updater.sh` run), delete `~/EmbyNET` (532 MB), and
  remove the Emby scripts and README sections from the MediaServer repo.

### Enhancements / ideas

Nothing yet.

## Series tracker

Deploy: [docs/DEPLOY.md](docs/DEPLOY.md) (Session 6).

### Monitor / follow up

- **Confirm the first VM run filled in.** Fresh database on the VM (Justin's choice,
  2026-12-20): the first ABS sync starts a minute after startup and the first catalog sync
  after 30 minutes. Check the Missing and Series lists look like the laptop test (about 656
  series) by the next day. (2026-12-20)
- **Confirm auto-deploy works.** After the next merge to main, `cat ~/backups/status/deploy.json`
  should show the new commit within about 15 minutes, and Settings → Jobs & backups in the
  tracker should list "Auto-deploy from GitHub". (2026-12-20)
- **Run the one-time tracker restore check** in docs/DEPLOY.md once the first nightly
  snapshot exists (after 03:00 Pacific). (2026-12-20)

- **Check sign-in with a non-admin ABS account.** Justin confirmed the public sign-in works
  (2026-12-23). Still to check: a non-admin account sees no Hygiene tab or Settings button, and
  Up Next opens on that person's profile. (2026-12-20)
- **Check the seedbox backup status appears in the tracker** once it is
  deployed. The UI reads `seedbox.json` and `seedbox-drill.json` from the
  mounted `~/backups/status` folder (Session 5, commit 7adefae); the Session 6
  compose service mounts it. (2026-12-20)
- **Check followed authors on the VM.** Will Wight and Drew Hayes are followed in the laptop
  test only; follow them on the VM (Authors tab) and check that Overworld (Mar 23, 2027) and
  Unconventional Classes show under From Followed Authors and on Upcoming after the next
  nightly catalog sync (PR 11). (2026-12-20)
- **Check the removal list after it deploys** (2026-12-20, this branch). The first ABS sync
  after the deploy also fixes an old gap: books deleted from ABS before now were still counted as
  owned, and they go back to Missing (or to ignored if they are on the removal list). Expect a few
  books to move to Missing then. The sync leaves books alone if more than a quarter of the library
  vanishes at once. Delete from server needs the tracker's `ABS_API_TOKEN` to belong to an ABS
  admin with delete permission; listening activity needs the same token to read `/api/users`.
- **Watch Goodreads links.** Track a book by link reads Goodreads pages without an API
  (PR 15); Goodreads can start blocking it at any time. If links stop matching, the tracker
  falls back to the title in the link and asks to confirm. (2026-12-20)

### To do

Phase 2, planned by Justin 2026-12-20, not started. Each needs its own design pass first.

- **Usenet availability and one-click send to SABnzbd.** Show whether a wanted book is on
  Usenet and send it to SABnzbd with one click. Needs: which indexer(s) and API keys, where
  SABnzbd runs and how the tracker reaches it, and which category it lands in so the book
  reaches ABS. (2026-12-20)
- **MyAnonamouse search.** Daily scan of the last 24-48 hours of uploads (filtered like
  Justin's MAM browse settings) plus a slow rolling search of wanted books over about 28-30
  days, through MAM's allowed Torrent Search (JSON) endpoint only. Audiobooks only, no
  auto-download, light load, its own `mam_id` session tied to the VM's IP. Account rules and
  sizing are in project memory (series tracker follow-ups). (2026-12-19, planned 2026-12-20)
- **Audible deal search.** Show wanted books that are on sale or in Plus. The price capture
  exists but is shelved (`catalog_sync.capture_deals`, `--deals`; the Deals toggle hides while
  there's no data), so this is mostly turning it on, scheduling it lightly and deciding which
  regions and thresholds to show. (2026-12-20)

### Enhancements / ideas

- **"No longer wanted" outside the series page.** The button is on each owned book and on the
  series in the series drawer. Books in no series (author page) and Up Next don't have it yet.
  (2026-12-20)
- **A removed book that comes back stays ignored.** If a book deleted through the removal list
  is added to ABS again, the tracker keeps it ignored instead of owned; unignore it from its
  series page. (2026-12-20)
- **Following a misspelled author adds an empty author.** The Authors tab's "Follow an
  author by name" creates the author if the name is unknown; a typo leaves an author with no
  books that discovery searches every night. Could look the name up on Audible first.
  (2026-12-20)
- **A pasted link for an owned book can add a second series name.** If Audible names the
  series differently from Audiobookshelf, tracking the link adds Audible's series next to
  the ABS one. (2026-12-20)
- **Matcher leftovers from Session 3:** a book loses its old series link when its main
  series changes; the ABS sync doesn't move an existing book to a corrected author; a book
  whose main series is ignored stays hidden even if another of its series is tracked.
  (2026-12-19)
- **MyAnonamouse search of wanted books** (Justin, 2026-12-19): daily scan of recent
  uploads plus a slow rolling search, audiobooks only, read-only via the allowed Torrent
  Search endpoint with its own mam_id. Details in project memory
  (series-tracker-followups.md). (2026-12-19)

## Oracle VM (deploys and Cloudflare)

Docs: [docs/DEPLOY.md](docs/DEPLOY.md).

### Monitor / follow up

Nothing yet.

### To do

- **Update cloudflared** when convenient (2026.11.1 → 2026.12.2 was available 2026-12-20).
  `latest` isn't re-pulled by auto-deploy: `docker compose pull cloudflared && docker compose
  up -d cloudflared`. All sites drop for a few seconds. (2026-12-20)

### Enhancements / ideas

Nothing yet.

## VM backups (meal planner, Mealie, series tracker data)

Docs: [docs/BACKUP.md](docs/BACKUP.md).

### Monitor / follow up

Nothing yet.

### To do

- **Second copy of the small backups in Backblaze B2.** Copy the VM backups (meal planner,
  Mealie, series tracker) and the seedbox settings backup to B2 as well as R2, not instead of it,
  so losing the Cloudflare account or a damaged R2 backup doesn't lose them. The meal planner data
  matters most, since it can't be downloaded again. Only a few GB, so pennies a month. Use a
  separate private B2 bucket with its own bucket-only key, not `nobleshrew-audiobooks`; movies and
  TV stay out. Not urgent, put off by Justin. Starts with Justin making the bucket and key.
  (2026-12-23)

### Enhancements / ideas

Nothing yet.
