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

## Meal planner

Items dated 2026-12-27 come from the full code review of that day (main at 9a3f409).

### Monitor / follow up

- **Check the review fixes once they're live** (2026-12-27, `planner/tests/test_review_fixes.py`).
  After about two days signed in the planner should show its sign-in page with "Your sign-in expired"
  instead of failing. Undo starts fresh: it can't revert attendance changes made before the deploy.
  If signing in every two days is a nuisance, set `TOKEN_TIME` (hours, default 48) on the Mealie
  service in docker-compose.yml; 336 matches the planner's own 14 days.

### To do

- **Keep a day's special marks.** Turning a meal on or off in the day dialog clears its "Eating
  leftovers" and "Henley's choice" marks, because `handleModalToggleMealPlanned` in App.vue doesn't
  send them. (2026-12-27)
- **Warn before importing a meal twice.** Importing the same planned meal into the shopping list again
  doubles its quantities. (2026-12-27)
- **Make recipe import all or nothing.** If it fails partway, an empty recipe stays in Mealie; if only
  the refresh afterwards fails, the page says the import failed and a retry makes a duplicate
  (`ingest.py`, `ingest_recipe_commit`). (2026-12-27)
- **Protect saved ratings on the Ratings page.** Scores can load as blank when meals arrive before
  ratings, and saving then overwrites the real score and note. Rating a penciled-in meal fails.
  (2026-12-27)
- **Ignore late answers when switching days.** Clicking quickly between days can show one day's
  recommendations under another (`loadDayDetails`). (2026-12-27)
- **Show errors.** Most buttons do nothing visible when their request fails, and some validation errors
  read "[object Object]". (2026-12-27)
- **Small page fixes** (2026-12-27): the shopping badge stays at 0 until the list is opened
  (`loadShoppingCount` is never called); the main calendar never shows the day-notes icon; new rules
  default to tomorrow after 4 PM Pacific (5 PM in summer); swiping on the calendar doesn't scroll on
  phones; the month arrows can skip a month from the 29th to the 31st.
- **Sync leftovers.** Prep time changed in Mealie never carries over, and people removed from Mealie
  stay active. (2026-12-27)

### Enhancements / ideas

- **Pin the loose Python packages** (`google-genai`, `beautifulsoup4`, `trafilatura`, `holidays`), so a
  rebuild can't change behavior. (2026-12-27)
- **Limit which addresses recipe import fetches.** A signed-in person can make the server fetch
  addresses inside the VM's own network. (2026-12-27)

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

- **Stop, don't continue, after a big loss.** When more than 50 files vanish, each night hides another 50
  and alerts. Old versions last 30 days, so the alert must be acted on in time. (2026-12-27, code review)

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
- **Watch the first Usenet sweeps.** The sweep runs at 03:05 Pacific and searches up to 100
  missing books a night (`USENET_SWEEP_PER_NIGHT`), never-checked first, so the ~1,375 released
  missing books take about two weeks. Check Settings → Jobs for its result, and the indexers'
  API usage in Prowlarr; lower the limit if an indexer runs out of daily calls (a book with no results costs a second search, by series name). Also check a few
  "On Usenet" matches are the right book (the match needs every title word plus the author's
  surname or the series name). Since 2026-12-27 a release far too small for the book's length is
  marked "Looks incomplete" (lengths fill in from Audible at each series' next catalog sync), and
  books checked "none" by older matching rules are searched again first (`RULES_VERSION`). (2026-12-21)
- **Check the first Usenet send gets filed.** Usenet is set up on the VM and a real send worked
  (2026-12-26: "Sean Oswald - Unique" downloaded in SABnzbd). Confirm the organizer files it and
  the book leaves Acquiring for owned after the next ABS sync. Acquiring lasts 24 hours; if
  downloads take longer, the book comes back to Missing. (2026-12-21)
- **Check the eight small tracker fixes once they're live** (2026-12-27, `tests/test_eight_fixes.py`).
  The first ABS sync turns any ignored book that is in the library into owned. The next catalog sync
  clears stored Audible placeholders, moves the Outlander international edition from #8.5 to #8, and
  reads what a box set holds from Audible's own number: Dirty Broken Savages and Forbidden Desires
  should cover books 1-4, Mage Errant's Publisher's Pack 1-2. It also puts books back on Missing
  that only counted as owned through a box set that is gone or doesn't hold them, so look over any
  sudden additions to Missing. For a set it still gets wrong, press the small books icon next to
  "Owned" in the series page and type the range.
- **Library items that share an ASIN** (laptop test, 2026-12-27). 14 books have more than one
  Audiobookshelf item with the same ASIN, and each sync links the book to a different one. Some look
  mis-tagged: "01 The Lies of Locke Lamora" and "02 Red Seas Under Red Skies" both carry the ASIN of
  The Republic of Thieves; eight are plain and "(Dramatized)" folders tagged as the same edition. Fix
  the ASINs in Audiobookshelf, and check which item "Delete from server" would delete for such a book.
- **Elantris is listed twice** (laptop test, 2026-12-27): owned, and again as missing under its UK
  listing (B008CQW70U). Two US editions share #1 in The Cosmere, and the UK listing is paired with
  whichever Audible names first. `link_regional_titles` could prefer the owned one.
- **Watch Goodreads links.** Track a book by link reads Goodreads pages without an API
  (PR 15); Goodreads can start blocking it at any time. If links stop matching, the tracker
  falls back to the title in the link and asks to confirm. (2026-12-20)

- **Watch the MyAnonamouse search.** On since 2026-12-26 (`backend/mam.py`, docs/DEPLOY.md
  "MyAnonamouse search"). "Check now" works. The first 06:25 look at new uploads failed on
  2026-12-27 for an unknown reason, because the error wasn't kept. Check that the next mornings'
  `mam_recent` in `/api/health` doesn't say `stopped_early`; if it does, the reason is in Settings →
  Jobs & backups → MyAnonamouse errors. Too many errors turn the search off until an admin turns it
  back on there. The slow search takes about four weeks to cover every
  missing book. (2026-12-27)

### To do

- **Ignore an empty library answer.** If Audiobookshelf wrongly answers with no items, the sync clears
  its item list and reports success. Books stay owned and the next good sync refills the list, but
  removals and hygiene are blank until then. Treat an empty answer as a failure when the library had
  items (`sync_abs.py`). (2026-12-27, code review)
- **Undo a crashed library sync.** A crash near the end still saves its half-finished changes; roll back
  before recording the failure. The next clean sync repairs it. (2026-12-27, code review)
- **Keep discovery going past one bad author.** One followed author with bad data stops the new-series
  check for the authors after them (`discover_new_series`). (2026-12-27, code review)
- **Fix the delete dialog's wording.** It says audiobooks aren't backed up; deleted ones can be brought
  back from B2 for 30 days. (2026-12-27, code review)
- **Reload an open series page after a Usenet check or send**, so its badge updates. (2026-12-27, code
  review)
- **Pass `LOGIN_SESSION_DAYS` to the container.** It is documented but missing from docker-compose.yml,
  so setting it does nothing. (2026-12-27, code review)

### Enhancements / ideas

- **Drop old alerts when a webhook is added.** Turning on webhook alerts would send everything queued
  so far, 100 at a time, however old. (2026-12-27, code review)
- **Small hardening** (2026-12-27, code review): `/api/health` shows raw error text without a tracker
  sign-in (Cloudflare Access still covers it); repeated wrong passwords lock that username out for 15
  minutes for everyone; the manual Usenet check has no cooldown; a release-day alert is missed if the
  tracker is down that morning.
- **Audible deal search.** Dropped from Phase 2 (Justin, 2026-12-21). Would show wanted books
  on sale or in Plus. The price capture exists but is shelved (`catalog_sync.capture_deals`,
  `--deals`; the Deals toggle hides while there's no data). (2026-12-20)

## Oracle VM (deploys and Cloudflare)

Docs: [docs/DEPLOY.md](docs/DEPLOY.md).

### Monitor / follow up

- **Install the new reboot time on the VM.** Automatic update reboots were set for 4 or 5 AM Pacific, in
  the middle of the backups; the repo now says 1 AM (2 AM in summer), but auto-deploy doesn't copy that
  file. On the VM: `sudo cp ~/family-meal-planner/infra/51auto-upgrades-local /etc/apt/apt.conf.d/`,
  then check with `apt-config dump | grep Reboot-Time` (should say 09:00). (2026-12-27)

### To do

Nothing yet.

### Enhancements / ideas

- **Update the ready-made images.** Auto-deploy never pulls newer `cloudflared`, `nginx` and `postgres`
  images, so the internet-facing tunnel stays at the version first downloaded. (2026-12-27, code review)

## VM backups (meal planner, Mealie, series tracker data)

Docs: [docs/BACKUP.md](docs/BACKUP.md); second copy in Backblaze B2:
[docs/B2_COPY.md](docs/B2_COPY.md).

### Monitor / follow up

- **Check the second copy's first nights.** Set up on the VM 2026-12-26; the first
  copy worked (1.2 GB, VM backup restored from B2 and matched). Look for a green "Second copy
  of the small backups (B2)" in the tracker's Settings two mornings in a row, and try
  `b2-copy-restore.sh vm` plus `restore.sh --drill` once from real B2. (2026-12-27)

### To do

- **Finish restore downloads before using them.** An interrupted download in `restore.sh` leaves a
  partial folder that the next restore treats as complete; `b2-copy-restore.sh` already downloads to a
  temporary name first. (2026-12-27, code review)
- **Clean up after failed backups.** Failed runs leave `.partial` folders behind. (2026-12-27, code
  review)

### Enhancements / ideas

Nothing yet.
