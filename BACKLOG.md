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

- **Watch the seedbox backup's R2 size.** Checked 2026-12-23: four good nightly
  runs, the restore drill passed, and the seedbox repository is 1.3 GB, growing
  about 40 MB a night while the daily/weekly/monthly history fills up (the whole
  bucket is 1.52 GB). It warns at 3 GB. If it keeps climbing past ~2 GB, check
  `restic stats latest --mode raw-data` and add excludes in
  `infra/seedbox/exclude.txt`. (2026-12-23)

### To do

Nothing yet.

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

- **Check the unsure matches cleared up.** The matcher now settles most of the 43 books that
  waited for a decision; 4 should be left (Masters of the Vortex and three Peter Pan
  collections). They clear on the first nightly catalog
  sync after the deploy that reaches their series. Also look at a series owned as a box set (Chrysalis, River
  of Fate): books 1-3 should show as owned (omnibus), and a missing book with a
  US and a UK title (Katheryn Howard, Six Tudor Queens #5) should show once, under the US title. (2026-12-24)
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
- **Look at the seedbox backup status in the tracker page.** The data side is
  confirmed (2026-12-23): the container reads the same `seedbox.json` and
  `seedbox-drill.json` as the VM and rates both green. The signed-in page
  itself has not been looked at yet (the API needs Justin's sign-in). (2026-12-20)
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
- **Set up Usenet on the VM** (Phase 2, 2026-12-21). Add `PROWLARR_URL`, `PROWLARR_API_KEY`,
  `SABNZBD_URL`, `SABNZBD_API_KEY` (and `SABNZBD_CATEGORY` if the audiobooks category isn't
  named `audiobooks`) to the VM's `.env`, then `docker compose up -d series-tracker`. Check the
  header shows Prowlarr and SABnzbd green after the next health check (Settings → Jobs → Provider
  health runs it now). SABnzbd's health check fails if the category doesn't exist.
- **Watch the first Usenet sweeps.** The sweep runs at 03:05 Pacific and searches up to 100
  missing books a night (`USENET_SWEEP_PER_NIGHT`), never-checked first, so the ~1,375 released
  missing books take about two weeks. Check Settings → Jobs for its result, and the indexers'
  API usage in Prowlarr; lower the limit if an indexer runs out of daily calls (a book with no results costs a second search, by series name). Also check a few
  "On Usenet" matches are the right book (the match needs every title word plus the author's
  surname or the series name). (2026-12-21)
- **Try one real send to SABnzbd.** Confirm the job lands in the audiobooks category, the
  organizer files it, and the book leaves Acquiring for owned after the next ABS sync. Acquiring
  lasts 24 hours; if downloads take longer, the book comes back to Missing. (2026-12-21)
- **Watch Goodreads links.** Track a book by link reads Goodreads pages without an API
  (PR 15); Goodreads can start blocking it at any time. If links stop matching, the tracker
  falls back to the title in the link and asks to confirm. (2026-12-20)

### To do

Phase 2 (Justin, 2026-12-21) is Usenet + SABnzbd (built, see Monitor above) and the MyAnonamouse
search. Audible deals were dropped from Phase 2 (now under ideas).

- **MyAnonamouse search.** Waiting on Justin to get MAM API access. Daily scan of the last
  24-48 hours of uploads (filtered like Justin's MAM browse settings) plus a slow rolling search
  of wanted books over about 28-30 days (~50 searches a day), through MAM's allowed Torrent
  Search (JSON) endpoint only. Audiobooks only, read-only, light load, its own `mam_id` session
  tied to the VM's IP (never Prowlarr's or the seedbox's). Hits are **link only** (Justin,
  2026-12-21): no send to the seedbox client. Slots into the Usenet design: a second `source`
  ('mam') in `availability_checks` / `availability_hits` (migration 012,
  `backend/availability.py`), its own sweep job, and the book's availability panel shows MAM
  hits with a link and no Send button. Account rules and sizing are in project memory (series
  tracker follow-ups). (2026-12-19, planned 2026-12-20, design 2026-12-21)

### Enhancements / ideas

- **Skip Audible's placeholder listings.** Audible fills some series with entries that were never
  sold (publisher "Series Advisor Placeholder", dated 2200). They show as TBA books that can't be
  bought, often next to a real copy that is owned (9 in the Pern series). Workaround: set the
  overlapping series to Ignored. (2026-12-24)
- **A foreign edition Audible numbers wrongly can join the wrong book.** "Written in My Own
  Heart's Blood (International Edition)" is numbered 8.5 in Outlander, so the regional pairing
  (PR 25) attaches it to the 8.5 novella. Harmless unless that edition is owned; the pairing
  could also compare titles. (2026-12-24)
- **Box sets that don't say how many books they hold.** "Complete Series" and "Publisher's Pack"
  only count for book 1, so later books in them can still show as missing (Dirty Broken Savages,
  Forbidden Desires, Mage Errant). Workaround: number the set as a range in Audiobookshelf
  ("1-3"), which the tracker follows. Could add a "this holds books 1 to N" setting. Also, when a box
  set leaves the library, the books it covered stay marked as owned. (2026-12-24)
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
- **Audible deal search.** Dropped from Phase 2 (Justin, 2026-12-21). Would show wanted books
  on sale or in Plus. The price capture exists but is shelved (`catalog_sync.capture_deals`,
  `--deals`; the Deals toggle hides while there's no data). (2026-12-20)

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
