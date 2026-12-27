# Series Tracker web UI (Session 5)

React 19 + Vite + Tailwind 4 + Lucide, TypeScript. It talks only to the Session 4 API
(`/api/*`) on the same origin. FastAPI serves the built files from `frontend/dist` at `/`
(see `backend/main.py`), so a production build needs no separate server.

## Views

* **Missing**: wanted, released books grouped by series. Copy "Author - Title", Mark Acquiring
  (hidden for 24 hours), Ignore, bulk select, Plus and Sale badges, "Deals only", and a
  "Slipped N×" badge that opens the release-date history.
  A one-line banner counts books that might already be in the library; Review opens a drawer
  with each one next to the owned book at that number, and what each choice does.
  "On Usenet" and "On MyAnonamouse" badges open a panel with the matching releases; the
  MyAnonamouse part is links only and shown to admins only.
* **Upcoming**: month calendar, "Coming up" pipeline, the no-date (TBA) panel and Add to Calendar.
* **Up Next**: the selected profile's active series, with listen / get / waiting next.
* **Series**: filters (tracking, has missing, unlinked upstream), bulk actions, and the
  watchlist dialog (search Audible, watch a series or an author).
* **Authors**: followed authors and their new books. A typed name Audible doesn't know comes back
  with the closest names before anything is added.
* **Narrators**: search, follow toggle, and "From Followed Narrators".
* **Hygiene**: ABS metadata issues grouped by kind, with Open in ABS and Dismiss.
* **No longer wanted**: on owned books in the series drawer, the author page and Up Next.
* **Series drawer**: books with their state, needs-review decisions, position locks, which books a
  box set holds; tracking
  mode, edition preference (non-matching editions greyed), novellas, completed, mapping lock,
  provider ids and aliases; a history tab from the audit log.
* **Settings drawer**: write-only key rotation with Test & Save, Export Overrides JSON, profiles
  (add a family member with their ABS token), notifications (mode, quiet hours, digest schedule,
  queued/failed list with retry), and jobs & backups.
* **Header**: search, Scan ABS, profile switcher, and the health bar (providers, the
  tracker's own database backups, the VM backup, database, scheduler, running jobs).
* **VM backup alert**: the VM's nightly backup and Sunday restore drill write status files
  (docs/BACKUP.md, "Status files"). The API reads them from `VM_BACKUP_STATUS_DIR`
  (default `/backup-status` when that folder exists, so mount
  `/home/ubuntu/backups/status:/backup-status:ro`). Red or amber shows a banner on every page;
  details are under Settings → Jobs & backups. This replaces phone alerts for backups. The
  seedbox backup's `seedbox.json` and `seedbox-drill.json` (docs/SEEDBOX_BACKUP.md) in the same
  folder are shown the same way once they exist; until then they're hidden. So is the VM's
  auto-deploy (`deploy.json`, docs/DEPLOY.md): a failed deploy shows a red banner.

Ownership rule shown in the UI: owning the other edition counts as owning the book
("Owned (other edition)"); a dramatization split into parts counts only when every part is
owned, and the drawer says which parts are owned while the book is still wanted. The backend
decides this (`backend/edition_coverage.py`); the UI reads `covered_by_edition`.

## Auth

Cloudflare Access stays in front at the edge. Inside it, the app shows its own sign-in page
(`src/components/SignIn.tsx`): people sign in with their Audiobookshelf username and password,
which the backend checks with ABS (`backend/login.py`) before setting an HttpOnly session cookie.
The UI stores no secret. The tracked list is shared by everyone who signs in; Hygiene and Settings
are only shown to (and only served to) ABS `root`/`admin` accounts. Up Next starts on the profile
whose ABS user signed in. Any API call that answers `401 sign_in_required` sends the page back to
the sign-in form.

In local dev the Vite proxy adds `X-Api-Write-Secret` from `API_WRITE_SECRET` (environment or the
repo's `.env`) on the server side, so the API answers without a session, but the page still asks
you to sign in (against the `ABS_URL` in `.env`).

## Develop

```bash
cd series-tracker/frontend
npm install
# API on :8790 (from series-tracker/): uvicorn backend.main:app --port 8790 --workers 1
npm run dev          # http://localhost:5173, proxies /api and /calendar to :8790
npm test             # unit tests (vitest)
npm run build        # type-check, then build to dist/ (served by FastAPI at /)
```

`TRACKER_API=http://host:port npm run dev` points the dev proxy at another API.
