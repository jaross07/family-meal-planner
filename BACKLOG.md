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

- **Phase 2: back up audiobooks to Backblaze B2.** Books only, not podcasts
  or video; about $9 a month for ~1.3 TB. Waiting on Justin to open a B2
  account and make a private bucket. Plan is in docs/SEEDBOX_BACKUP.md,
  "Phase 2". (2026-12-20)
- **Delete the old manual ABS backups on the seedbox** once the first backup
  is confirmed: `~/abs_backup.tar.gz` and `~/abs_backup_2026-12-07_2315.tar.gz`
  (3.7 GB together). (2026-12-20)

### Enhancements / ideas

- **Lower the VM backup's R2 cap.** The VM backup may use up to
  `OFFSITE_MAX_GB=8` in the same bucket the seedbox backup now shares, and
  the R2 free tier is 10 GB for the whole bucket. Something like 6 GB would
  keep the two under 10 GB together. (2026-12-20)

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

- **Check the seedbox backup status appears in the tracker** once it is
  deployed. The UI reads `seedbox.json` and `seedbox-drill.json` from the
  mounted `~/backups/status` folder (Session 5, commit 7adefae); the Session 6
  compose service mounts it. (2026-12-20)
- **Check followed authors on the VM.** Will Wight and Drew Hayes are followed in the laptop
  test only; follow them on the VM (Authors tab) and check that Overworld (Mar 23, 2027) and
  Unconventional Classes show under From Followed Authors and on Upcoming after the next
  nightly catalog sync (PR 11). (2026-12-20)
- **Watch Goodreads links.** Track a book by link reads Goodreads pages without an API
  (PR 15); Goodreads can start blocking it at any time. If links stop matching, the tracker
  falls back to the title in the link and asks to confirm. (2026-12-20)

### To do

Nothing yet.

### Enhancements / ideas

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

- **Remove the leftover Chaptarr route and Access app.** Chaptarr was removed in PR 1, but
  the tunnel still routes `chaptarr.nobleshrew.com` to `http://chaptarr:8789` and the
  "chaptarr" Access application (with a Bypass on `/api*`) still exists. Delete both in
  Cloudflare. (2026-12-20)

### Enhancements / ideas

Nothing yet.

## VM backups (meal planner, Mealie, series tracker data)

Docs: [docs/BACKUP.md](docs/BACKUP.md).

### Monitor / follow up

Nothing yet.

### To do

Nothing yet.

### Enhancements / ideas

Nothing yet.
