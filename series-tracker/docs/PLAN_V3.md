## **Audiobook Series Tracker — Architecture & Multi-Session Build Plan (v3)**

System architecture, data schema, and multi-session roadmap for tracking, gap analysis, and release monitoring.

### **1\. Project Goals & Core Constraints**

* **Sole source of truth.** The existing Audiobookshelf (ABS) instance on Whatbox (\~600+ authors, \~1,770+ audiobooks). The tracker uses no SSHFS mounts and no filesystem scans, and does no re-tagging or re-mapping of directories, print stubs, or companion .pdf files.  
* **Persistent state and background automation.** Server-side SQLite in WAL mode with FTS5. APScheduler jobs decouple ABS ingestion from external API rate limits.  
* **Four-tier metadata waterfall:**  
  * **Primary:** Audible unauthenticated catalog API plus Audnexus for series relationships, ASINs, and narration credits.  
  * **Secondary:** Hardcover GraphQL, the Apple Books / iTunes Search API (grouped by collectionId), and ABS community custom metadata providers (provider.vito0912.de/soundbooththeater, /podium, /graphicaudio, meta.audiosilo.app/abs).  
  * **Tertiary:** Google Books and Open Library, used only for ISBN cover and description lookups, never for bibliography discovery.  
* **Series sequence and edition intelligence.**  
  * Omnibus ranges: sequence "1-3" satisfies volumes 1, 2, and 3\.  
  * Decimal novellas are tracked independently.  
  * Print and eBook editions are deduplicated.  
  * **New:** a per-series edition preference (standard, dramatized/full-cast, or both). This prevents GraphicAudio or Soundbooth editions from showing as missing when only the standard edition is wanted, and the reverse.  
* **Core user workflows:**  
  * Sub-10ms global search across authors, series, books, narrators, and identifiers.  
  * Strict separation of three buckets:  
    * **Missing / Wanted:** released (date on or before today) or undated back-catalog.  
    * **Upcoming:** date after today.  
    * **Announced / TBA:** placeholder dates in year 2100 or later.  
  * A visual release calendar, an RFC 5545 `/calendar.ics` feed, and webhooks (ntfy / Discord / Pushover).  
  * Per-series tracking modes (full\_series, future\_only, ignored) plus an include\_novellas toggle.  
  * **New:** release-date history with slip detection. Cards show a "Slipped Nx" badge and a full date-change timeline.  
  * **New:** notification delivery modes (instant, digest, or hybrid), quiet hours, and suppression of alerts on the first sync.  
* **Narrator tracking.**  
  * Narrators are indexed across owned and upstream catalogs.  
  * Narrator switches within a series are flagged.  
  * **New:** following a narrator triggers alerts for new releases by that narrator, even outside series already tracked.  
* **Advanced series and author controls.**  
  * "Watch for New Series \#1" monitoring per author.  
  * A manual watchlist for unowned authors and series, with auto re-linking once acquired.  
  * Completed/dormant series detection.  
  * Field locks and alias merging.  
  * **New:** an override audit log recording who changed what and when, with the actor taken from the Cloudflare Access JWT email claim.  
* **Family listening awareness (new).**  
  * Each family member can register an ABS profile.  
  * "Up Next in Active Series" is computed per profile, with a profile switcher in the UI.  
  * This replaces the single-token `/api/me/items-in-progress` model.  
* **Deal awareness (new).**  
  * Wanted items display Audible Plus inclusion and current sale price.  
  * A filter shows Plus-included or discounted titles.  
  * Prices are informational only, with no purchasing automation.  
* **ABS metadata hygiene (new).**  
  * A read-only report lists owned items missing an ASIN, missing series metadata, carrying unparseable sequences, or duplicated by ASIN.  
  * The report never writes to ABS.  
* **Fully decoupled acquisition.** The existing workflow is preserved unchanged: audiobook\_stager.py → Syncthing → audiobook\_organizer.py (Author/Series/\#\# Title/) → ABS ingestion.  
* **Hosting and security.**  
  * Deployed in \~/family-meal-planner/docker-compose.yml on the OCI instance (family-planner-vnic).  
  * Routed through cloudflared to [https\://books.nobleshrew.com](https://books.nobleshrew.com) under the Cloudflare Zero Trust **Family access** policy.  
* **Write-only encrypted key rotation.**  
  * API credentials can be rotated from the UI.  
  * Values are stored Fernet-encrypted in `app_settings`, keyed by a dedicated `SETTINGS_ENCRYPTION_KEY`, with fallback to the root .env.  
  * `GET /api/settings` returns only metadata (configured, source, last\_verified\_at).  
* **Health observability.**  
  * Health and schema drift are tracked for ABS and all 6 metadata providers.  
  * **New:** backup restore verification status is part of the health bar.  
* **Language and format guardrails.** `ALLOWED_LANGUAGES=en`, and abridged editions are rejected.

  ### **2\. Prior Tools Evaluated & Lessons Learned**

| Tool | Failure modes | Takeaway applied |
| ----- | ----- | ----- |
| Complete Series V2 | Stateless (localStorage only), a 3–5 minute full ABS scrape every session, no global search or unified release views | Persistent server-side SQLite with FTS5, and a local owned-item cache for instant differential scans |
| Bindery | OpenLibrary lifetime bibliographies added 29,589 unwanted works to Wanted; conflicted with the organizer | Discovery limited to series chains with at least one owned item, or explicit watchlist entries |
| Chaptarr | Fragile SSHFS mounts, print/eBook stubs ingested, false .pdf warnings | Metadata only via ABS HTTP APIs, with no disk operations |
| AudibleCalendar, Wizarrd, Series Tracker | Brittle scraping, Audible-only; failed when authors went wide | Multi-source waterfall |
| Beets-Audible, Readarr, m4b-tool, Shelfmark | Unmaintained, high memory use, crashes on non-standard M4B tags | Total isolation from containers; operate only on ABS entity IDs |

  ### **3\. System Architecture & Infrastructure**

  #### **Compute & Host**

* **Platform:** OCI compute instance, ubuntu@100.77.98.36 (family-planner-vnic).  
* **Project:** \~/family-meal-planner/series-tracker/, tracked in jaross07/family-meal-planner.  
* **Data volume:** `./series-tracker/data:/data`. The database is gitignored. Snapshots are written to `/data/backups/` and copied off-host by `scripts/backup.sh`.

  #### **Networking & Access**

* **Containers and ingress:**  
  * Docker Compose internal bridge, bound to 127.0.0.1:8790.  
  * Cloudflare Tunnel maps [https\://books.nobleshrew.com](https://books.nobleshrew.com) → [http\://series-tracker:8790](http://series-tracker:8790).  
* **Path policies:**  
  * `/` and `/api/*` sit behind the Zero Trust **Family access** policy.  
  * `/calendar/*` has a **Bypass** policy, protected by the CALENDAR\_TOKEN path and served with `Cache-Control: no-store`.  
* **App-level checks:**  
  * Mutating endpoints validate `Cf-Access-Jwt-Assertion` against `CF_ACCESS_AUD` and `CF_ACCESS_TEAM_DOMAIN`.  
  * `API_WRITE_SECRET` is only for machine-to-machine calls.  
  * The JWT `email` claim is recorded as the actor in `override_audit`.

    #### **Environment (\~/family-meal-planner/.env)**

```
ABS_URL=https://audiobookshelf.nobleshrew.box.ca/audiobookshelf
ABS_API_TOKEN=<ABS_BEARER_TOKEN>                # Default/admin profile token
ABS_LIBRARY_ID=d80daa17-1cd5-42e7-85a3-16f10be49afb
HARDCOVER_API_KEY=<HARDCOVER_GRAPHQL_BEARER_TOKEN>
GOOGLE_BOOKS_API_KEY=<GOOGLE_BOOKS_REST_API_KEY>
AUDIBLE_REGIONS=us,uk
ALLOWED_LANGUAGES=en
WEBHOOK_URL=https://ntfy.sh/<PRIVATE_TOPIC_UUID>
NOTIFY_MODE=hybrid                              # instant | digest | hybrid
QUIET_HOURS=22:00-07:00                         # Local time; empty disables
DIGEST_CRON=0 8 * * SUN                         # Weekly digest schedule
CALENDAR_TOKEN=<HIGH_ENTROPY_TOKEN_UUID>
SETTINGS_ENCRYPTION_KEY=<32_BYTE_BASE64_FERNET_KEY>
CF_ACCESS_AUD=<CLOUDFLARE_ACCESS_AUDIENCE_TAG>
CF_ACCESS_TEAM_DOMAIN=https://old-violet-0b7d.cloudflareaccess.com
API_WRITE_SECRET=<RANDOM_SECRET_FOR_M2M_MUTATIONS>
BACKUP_RETENTION_DAYS=14
TZ=America/Los_Angeles
SQLITE_DB_PATH=/data/tracker.db
PORT=8790
```

Additional family-member ABS tokens are not stored in .env. They are added through the UI Profiles panel and saved encrypted in `app_settings` under keys `ABS_PROFILE_TOKEN_<profile_id>`.

#### **Supporting Services**

* **Cover cache:** `/data/covers/{book_id}.jpg` (\~72 MB), served via `/api/covers/{book_id}`. Outbound hosts are checked against an allowlist.  
* **Health probe:** `GET /api/health` checks SQLite read/write and scheduler liveness, and is wired to the Docker healthcheck.

  ### **4\. Database Schema (SQLite \+ FTS5) & Migration Runner**

Pragmas: `journal_mode=WAL; foreign_keys=ON; synchronous=NORMAL; busy_timeout=10000;`. Migrations in `migrations/` are applied in order on startup and tracked in `schema_migrations`.

sql

```sql
CREATE TABLE schema_migrations (
    version TEXT PRIMARY KEY,
    applied_at DATETIME DEFAULT CURRENT_TIMESTAMP
);

CREATE TABLE app_settings (
    key TEXT PRIMARY KEY,                      -- 'ABS_API_TOKEN', 'ABS_PROFILE_TOKEN_<id>', 'NOTIFY_MODE', ...
    encrypted_value TEXT NOT NULL,             -- Fernet via SETTINGS_ENCRYPTION_KEY
    updated_at DATETIME DEFAULT CURRENT_TIMESTAMP,
    last_verified_at DATETIME
);

CREATE TABLE provider_health (
    provider_name TEXT PRIMARY KEY,            -- abs, audible, audnexus, hardcover, apple_books, abs_community, google_books
    status TEXT NOT NULL CHECK (status IN ('healthy', 'degraded', 'broken')),
    http_status INTEGER,
    schema_valid INTEGER NOT NULL DEFAULT 1,
    error_message TEXT,
    last_checked_at DATETIME DEFAULT CURRENT_TIMESTAMP,
    last_healthy_at DATETIME
);

-- Family listening profiles (NEW)
CREATE TABLE abs_profiles (
    id TEXT PRIMARY KEY,                       -- UUID v4
    display_name TEXT NOT NULL,
    abs_user_id TEXT UNIQUE,                   -- Resolved via GET /api/me on Test & Save
    token_setting_key TEXT NOT NULL,           -- 'ABS_API_TOKEN' for default, else 'ABS_PROFILE_TOKEN_<id>'
    is_default INTEGER NOT NULL DEFAULT 0,
    active INTEGER NOT NULL DEFAULT 1,
    created_at DATETIME DEFAULT CURRENT_TIMESTAMP
);

CREATE TABLE authors (
    id TEXT PRIMARY KEY,
    name TEXT NOT NULL,
    normalized_name TEXT NOT NULL UNIQUE,
    abs_author_id TEXT UNIQUE,
    audible_author_asin TEXT,
    hardcover_author_id INTEGER,
    watch_new_series INTEGER NOT NULL DEFAULT 0,
    aliases_json TEXT,
    ignored INTEGER NOT NULL DEFAULT 0,
    next_sync_after DATETIME,
    consecutive_failures INTEGER NOT NULL DEFAULT 0,
    created_at DATETIME DEFAULT CURRENT_TIMESTAMP,
    updated_at DATETIME DEFAULT CURRENT_TIMESTAMP
);
CREATE INDEX idx_authors_abs_id ON authors(abs_author_id);
CREATE INDEX idx_authors_next_sync ON authors(next_sync_after);

CREATE TABLE series (
    id TEXT PRIMARY KEY,
    title TEXT NOT NULL,
    normalized_title TEXT NOT NULL,
    author_id TEXT NOT NULL REFERENCES authors(id) ON DELETE CASCADE,
    abs_series_id TEXT UNIQUE,
    audible_series_asin TEXT,
    hardcover_series_id INTEGER,
    apple_collection_id TEXT,
    custom_provider_id TEXT,
    provider_mode TEXT NOT NULL DEFAULT 'auto' CHECK (provider_mode IN ('auto', 'audible', 'hardcover', 'both', 'apple', 'community', 'all')),
    tracking_mode TEXT NOT NULL DEFAULT 'full_series' CHECK (tracking_mode IN ('full_series', 'future_only', 'ignored')),
    include_novellas INTEGER NOT NULL DEFAULT 1,
    edition_preference TEXT NOT NULL DEFAULT 'standard' CHECK (edition_preference IN ('standard', 'dramatized', 'both')), -- NEW
    is_completed INTEGER NOT NULL DEFAULT 0,
    mapping_locked INTEGER NOT NULL DEFAULT 0,
    aliases_json TEXT,
    next_sync_after DATETIME,
    consecutive_failures INTEGER NOT NULL DEFAULT 0,
    last_synced_at DATETIME,                   -- NULL = never synced; drives first-sync suppression
    created_at DATETIME DEFAULT CURRENT_TIMESTAMP,
    updated_at DATETIME DEFAULT CURRENT_TIMESTAMP,
    UNIQUE(author_id, normalized_title)
);
CREATE INDEX idx_series_author_id ON series(author_id);
CREATE INDEX idx_series_audible_asin ON series(audible_series_asin);
CREATE INDEX idx_series_next_sync ON series(next_sync_after);

CREATE TABLE narrators (
    id TEXT PRIMARY KEY,
    name TEXT NOT NULL,
    normalized_name TEXT NOT NULL UNIQUE,
    followed INTEGER NOT NULL DEFAULT 0,
    last_scanned_at DATETIME,                  -- NEW: narrator new-release scan watermark
    created_at DATETIME DEFAULT CURRENT_TIMESTAMP
);
CREATE INDEX idx_narrators_followed ON narrators(followed);

CREATE TABLE books (
    id TEXT PRIMARY KEY,
    series_id TEXT REFERENCES series(id) ON DELETE CASCADE,
    author_id TEXT NOT NULL REFERENCES authors(id) ON DELETE CASCADE,
    co_authors_json TEXT,
    title TEXT NOT NULL,
    normalized_title TEXT NOT NULL,
    sequence TEXT,
    sequence_num REAL,
    manual_sequence REAL,
    is_omnibus INTEGER NOT NULL DEFAULT 0,
    omnibus_start REAL,
    omnibus_end REAL,
    asin TEXT,
    alt_asins_json TEXT,
    isbn TEXT,
    hardcover_book_id INTEGER,
    publisher TEXT,                            -- NEW: drives edition_type detection
    edition_type TEXT NOT NULL DEFAULT 'standard' CHECK (edition_type IN ('standard', 'dramatized')), -- NEW
    source_provider TEXT NOT NULL CHECK (source_provider IN ('abs', 'audible', 'hardcover', 'apple_books', 'abs_community', 'google_books')),
    release_date DATE,
    release_status TEXT NOT NULL DEFAULT 'released' CHECK (release_status IN ('released', 'upcoming', 'tba')),
    ownership_status TEXT NOT NULL DEFAULT 'missing' CHECK (ownership_status IN ('owned', 'owned_via_omnibus', 'pending_ingest', 'missing', 'ignored')),
    pending_ingest_at DATETIME,
    match_confidence TEXT NOT NULL DEFAULT 'exact' CHECK (match_confidence IN ('exact', 'range', 'fuzzy', 'needs_review')),
    abs_item_id TEXT,
    cover_path TEXT,
    narrator_mismatch INTEGER NOT NULL DEFAULT 0,
    audible_plus INTEGER,                      -- NEW: NULL unknown, 0 no, 1 included
    price_list REAL,                           -- NEW
    price_sale REAL,                           -- NEW: NULL when not discounted
    price_currency TEXT,                       -- NEW: primary AUDIBLE_REGIONS entry
    price_checked_at DATETIME,                 -- NEW
    description TEXT,
    first_seen_at DATETIME DEFAULT CURRENT_TIMESTAMP,
    release_date_updated_at DATETIME DEFAULT CURRENT_TIMESTAMP
);
CREATE INDEX idx_books_series_sequence ON books(series_id, sequence_num);
CREATE UNIQUE INDEX idx_books_unique_asin ON books(asin) WHERE asin IS NOT NULL;
CREATE UNIQUE INDEX idx_books_dedup_series ON books(series_id, round(COALESCE(manual_sequence, sequence_num, -1.0), 2), normalized_title) WHERE series_id IS NOT NULL;
CREATE INDEX idx_books_dedup_standalone ON books(author_id, normalized_title);
CREATE INDEX idx_books_confidence ON books(match_confidence);
CREATE INDEX idx_books_ownership_status ON books(ownership_status);
CREATE INDEX idx_books_release_status ON books(release_status);
CREATE INDEX idx_books_release_date ON books(release_date);
CREATE INDEX idx_books_pending_ingest ON books(pending_ingest_at);
CREATE INDEX idx_books_deals ON books(audible_plus, price_sale);

-- Many-to-many narrators (NEW; replaces books.narrator TEXT)
CREATE TABLE book_narrators (
    book_id TEXT NOT NULL REFERENCES books(id) ON DELETE CASCADE,
    narrator_id TEXT NOT NULL REFERENCES narrators(id) ON DELETE CASCADE,
    PRIMARY KEY (book_id, narrator_id)
);
CREATE INDEX idx_book_narrators_narrator ON book_narrators(narrator_id);

-- Release-date change history (NEW)
CREATE TABLE release_date_history (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    book_id TEXT NOT NULL REFERENCES books(id) ON DELETE CASCADE,
    old_date DATE,                             -- NULL when first assigned
    new_date DATE,                             -- NULL when withdrawn to TBA
    source_provider TEXT NOT NULL,
    changed_at DATETIME DEFAULT CURRENT_TIMESTAMP
);
CREATE INDEX idx_rdh_book ON release_date_history(book_id, changed_at);

CREATE TABLE owned_items (
    abs_item_id TEXT PRIMARY KEY,
    title TEXT NOT NULL,
    author_name TEXT NOT NULL,
    series_name TEXT,
    sequence TEXT,
    asin TEXT,
    isbn TEXT,
    rel_path TEXT,
    added_at INTEGER
);
CREATE INDEX idx_owned_asin ON owned_items(asin);
CREATE INDEX idx_owned_author_title ON owned_items(author_name, title);

-- Per-profile listening progress (NEW; replaces owned_items.in_progress)
CREATE TABLE profile_progress (
    profile_id TEXT NOT NULL REFERENCES abs_profiles(id) ON DELETE CASCADE,
    abs_item_id TEXT NOT NULL REFERENCES owned_items(abs_item_id) ON DELETE CASCADE,
    progress REAL NOT NULL DEFAULT 0,          -- 0.0 to 1.0
    is_finished INTEGER NOT NULL DEFAULT 0,
    last_listened_at INTEGER,                  -- ABS epoch ms
    PRIMARY KEY (profile_id, abs_item_id)
);
CREATE INDEX idx_progress_active ON profile_progress(profile_id, is_finished, last_listened_at);

-- Notifications (FIXED: closed statement, dedupe_key replaces partial indexes)
CREATE TABLE notifications_log (
    id TEXT PRIMARY KEY,
    book_id TEXT REFERENCES books(id) ON DELETE SET NULL,
    series_id TEXT REFERENCES series(id) ON DELETE SET NULL,
    narrator_id TEXT REFERENCES narrators(id) ON DELETE SET NULL,
    provider_name TEXT,
    event_type TEXT NOT NULL CHECK (event_type IN (
        'new_announcement', 'date_assigned', 'date_changed', 'released_today',
        'narrator_change', 'narrator_new_release', 'new_series_launch',
        'provider_degraded', 'backup_failed', 'digest')),
    dedupe_key TEXT NOT NULL UNIQUE,
    delivery_status TEXT NOT NULL DEFAULT 'queued' CHECK (delivery_status IN ('queued', 'sent', 'suppressed', 'failed')),
    attempts INTEGER NOT NULL DEFAULT 0,
    created_at DATETIME DEFAULT CURRENT_TIMESTAMP,
    sent_at DATETIME,
    payload TEXT NOT NULL
);
CREATE INDEX idx_notif_delivery ON notifications_log(delivery_status, created_at);

-- Override audit log (NEW)
CREATE TABLE override_audit (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    entity_type TEXT NOT NULL CHECK (entity_type IN ('author', 'series', 'book', 'narrator', 'profile', 'setting')),
    entity_id TEXT NOT NULL,
    field TEXT NOT NULL,
    old_value TEXT,                            -- Settings: always NULL (never log secrets)
    new_value TEXT,                            -- Settings: always NULL (never log secrets)
    actor TEXT NOT NULL,                       -- CF Access email, 'm2m', or 'system'
    changed_at DATETIME DEFAULT CURRENT_TIMESTAMP
);
CREATE INDEX idx_audit_entity ON override_audit(entity_type, entity_id, changed_at);

-- Backup verification (NEW)
CREATE TABLE backup_checks (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    snapshot_file TEXT NOT NULL,
    checked_at DATETIME DEFAULT CURRENT_TIMESTAMP,
    integrity_ok INTEGER NOT NULL,
    row_counts_json TEXT,                      -- Counts per core table vs. live DB
    status TEXT NOT NULL CHECK (status IN ('passed', 'failed')),
    error_message TEXT
);

CREATE TABLE sync_runs (
    id TEXT PRIMARY KEY,
    job_type TEXT NOT NULL CHECK (job_type IN ('abs_sync', 'catalog_sync', 'release_check', 'narrator_scan', 'digest', 'backup', 'backup_verify')),
    started_at DATETIME NOT NULL,
    finished_at DATETIME,
    status TEXT NOT NULL CHECK (status IN ('running', 'success', 'failed')),
    items_processed INTEGER DEFAULT 0,
    new_missing_count INTEGER DEFAULT 0,
    new_upcoming_count INTEGER DEFAULT 0,
    error_summary TEXT
);

CREATE VIRTUAL TABLE search_fts USING fts5(
    entity_type UNINDEXED,                     -- 'author', 'series', 'book', 'narrator'
    entity_id UNINDEXED,
    author_name,
    series_title,
    book_title,
    narrator,                                  -- Space-joined from book_narrators
    asin,
    isbn
);
```

#### **Notification Dedupe Key Rules**

| Event | dedupe\_key format | Effect |
| ----- | ----- | ----- |
| new\_announcement | `new:{book_id}` | Once per book |
| date\_assigned | `assigned:{book_id}:{new_date}` | Re-alerts if a TBA book gets a different date later |
| date\_changed | `changed:{book_id}:{new_date}` | One alert per distinct slip |
| released\_today | `released:{book_id}:{release_date}` | Once per actual release date |
| narrator\_change | `narrchg:{book_id}:{narrator_id}` | Once per book/narrator pair |
| narrator\_new\_release | `narrnew:{narrator_id}:{asin}` | Once per narrator/title |
| new\_series\_launch | `series:{series_id}` | Once per series |
| provider\_degraded | `degraded:{provider}:{last_healthy_at}` | Once per outage episode |
| backup\_failed | `backup:{snapshot_file}` | Once per snapshot |
| digest | `digest:{period_start}` | Once per digest window |

Inserts use `INSERT ... ON CONFLICT(dedupe_key) DO NOTHING`.

#### **Hygiene Report (view, NEW)**

sql

```sql
CREATE VIEW v_abs_hygiene AS
SELECT abs_item_id, title, author_name, 'missing_asin' AS issue FROM owned_items WHERE asin IS NULL OR asin = ''
UNION ALL
SELECT abs_item_id, title, author_name, 'missing_series' FROM owned_items WHERE series_name IS NULL OR series_name = ''
UNION ALL
SELECT abs_item_id, title, author_name, 'unparseable_sequence' FROM owned_items
  WHERE sequence IS NOT NULL AND sequence <> ''
    AND sequence NOT GLOB '[0-9]*'
UNION ALL
SELECT o.abs_item_id, o.title, o.author_name, 'duplicate_asin' FROM owned_items o
  WHERE o.asin IN (SELECT asin FROM owned_items WHERE asin IS NOT NULL AND asin <> '' GROUP BY asin HAVING COUNT(*) > 1);
```

`missing_series` will flag legitimate standalones. The UI provides a per-item "Standalone, dismiss" action, which is stored in `override_audit` as entity\_type `book`, field `hygiene_dismissed`.

### **5\. Metadata Sync & Matching Pipeline**

**Concurrency and upsert principles**

* aiosqlite with `busy_timeout=10000`.  
* A single Uvicorn worker (`--workers 1`), so the in-process `asyncio.Lock` and APScheduler are never duplicated.  
* Commits are made per series.  
* Upserts use `ON CONFLICT DO UPDATE` and preserve user overrides (ignored, manual\_sequence, mapping\_locked, aliases\_json, is\_completed, edition\_preference).

  #### **Step A: ABS Library Sync (sync\_abs.py, every 6h / manual)**

1. **Library pull.** Paginate `/api/libraries/{id}/items?minified=1&limit=500` and `/api/libraries/{id}/series?limit=500`. Upsert `owned_items`.  
2. **Per-profile progress (new).**  
   * For each active `abs_profiles` row, call `GET /api/me/items-in-progress` and `GET /api/me` (`mediaProgress`) with that profile's decrypted token.  
   * Upsert `profile_progress`.  
   * A failed profile token marks only that profile degraded; it does not fail the run.  
3. **Entity creation and watchlist re-linking.**  
   * Match on the ABS ID first, then on normalized name/title (including aliases) where the ABS ID is NULL.  
   * Backfill the ABS ID, else insert.  
   * Manually followed entities are never deleted.  
4. **Ownership realignment.**  
   * Local transition of missing/pending\_ingest to owned.  
   * pending\_ingest older than 24h reverts to missing.  
   * An optional `POST /api/libraries/{id}/scan` triggers a rescan.  
5. **Hygiene refresh (new).** `v_abs_hygiene` is a live view, so no extra work is needed. The run summary records the issue counts.

   #### **Step B: Upstream Catalog Waterfall (catalog\_sync.py, every 24h)**

1. **Audible primary.**  
   * Product lookup by ASIN (relationships, product\_attrs, product\_desc, media, contributors), then the parent series ASIN lookup.  
   * Audnexus is used for dates and narrators.  
   * Owned items without an ASIN fall back to title/author search.  
   * Regions follow `AUDIBLE_REGIONS`.  
2. **Price and Plus capture (new).**  
   * For Wanted and Upcoming books only, request the plan and price response groups.  
   * Exact group names must be verified against the live API in Session 2\. Candidates: `product_plans`, `price`.  
   * Store `audible_plus`, `price_list`, `price_sale`, `price_currency`, `price_checked_at`.  
   * Owned books are skipped to limit calls.  
3. **Edition detection (new).** `edition_type = 'dramatized'` when any of these hold:  
   * The publisher matches an allowlist (GraphicAudio, Soundbooth Theater).  
   * Format or title markers include "Dramatized Adaptation" or "Full Cast".  
   * The source is the /graphicaudio or /soundbooththeater community provider.  
4. **Hardcover secondary.**  
   * Triggered when Audible returns no series relationship, or `provider_mode` is `hardcover` or `both`.  
   * Resolve by the stored `hardcover_series_id` first, else by `_ilike` series name with contributions-author matching.  
   * Prefer audiobook editions (`reading_format_id = 2`).  
   * Token bucket limit of 30 req/min or less.  
5. **Apple Books and community providers.**  
   * collectionId grouping.  
   * Community hosts use 5s timeouts and a circuit breaker that trips after 3 errors per pass.  
   * The hostname allowlist applies.  
6. **New Series \#1 discovery.** For authors with `watch_new_series = 1`.  
7. **Manual watchlist ingestion.** Search is debounced (500ms or more, 3 characters minimum), cached for 10 minutes, and runs providers in parallel with 3s timeouts.  
8. **Google Books / Open Library.** Covers and descriptions only.  
9. **Schema assertions.** On unexpected structure, set `schema_valid = 0` and `status = 'broken'`, and queue `provider_degraded`.  
10. **Language and format filters.** `ALLOWED_LANGUAGES` applies and abridged editions are rejected.  
11. **Release-date change capture (new).**  
    * Before updating `books.release_date`, compare old to new.  
    * If they differ, insert into `release_date_history` and update `release_date_updated_at`.  
    * Queue `date_assigned` (old date NULL or 2100+) or `date_changed` (old date was concrete).

      #### **Step B2: Narrator New-Release Scan (narrator\_scan, weekly, Mon 06:00) (new)**

* For each narrator with `followed = 1`, query the Audible catalog search with the narrator parameter, sorted by release date and limited to the first 2 pages.  
* Apply the language, unabridged, and edition filters.  
* For each result released or announced after `last_scanned_at`:  
  * Upsert the book. A book outside tracked series is stored with `series_id` NULL, or linked to its series as follow-only.  
  * Queue `narrator_new_release`.  
* Results do **not** auto-add to Missing unless the series is already tracked. Otherwise they appear in a "From Followed Narrators" panel.  
* Update `last_scanned_at`.

  #### **Step C: Ownership Matching (matcher.py)**

1. **Exact match and dedup precedence.**  
   * ASIN, including `alt_asins_json`.  
   * Then `hardcover_book_id` / ISBN.  
   * Then composite `(series_id, round(COALESCE(manual_sequence, sequence_num, -1.0), 2), normalized_title)`.  
   * Standalones dedupe on `(author_id, normalized_title)`.  
2. **Omnibus range expansion.** Regex `^(\d+(\.\d+)?)\s*[-–—]\s*(\d+(\.\d+)?)$` populates `omnibus_start`/`omnibus_end`. Books covered by the range become `owned_via_omnibus`.  
3. **Decimal novellas.** Tracked independently. Hidden from Wanted when `include_novellas = 0`.  
4. **Edition filtering (new).**  
   * When `series.edition_preference` is not `both`, books whose `edition_type` differs from the preference are excluded from Missing/Wanted counts and views.  
   * They remain in the series drawer, greyed out.  
   * Ownership is still recorded: owning a dramatized edition does not mark the standard edition owned, and vice versa.  
5. **Fuzzy fallback.** Affix and subtitle stripping and Roman numeral normalization. Token-sort ratio of 0.88 or higher counts as fuzzy owned; a different title at a number the library already owns goes to `needs_review` (December 24, 2026: similar titles without a number no longer do; `same_book_at_number`, box sets named in titles and `settle_reviews` answer most of these without asking; a listing Audible may not sell in the home region (`distribution_rights_region`) is another title of the home listing at that number, see `link_regional_titles`).  
6. **Narrator continuity.**  
   * Populate `book_narrators`.  
   * If an upcoming or missing book's narrator set does not intersect the previous volume's set, set `narrator_mismatch = 1` and queue `narrator_change`.  
7. **Alias merging.** Uses `aliases_json`.  
8. **FTS rebuild.** Transactional rebuild across authors, series, books, and narrators.

   #### **Step D: Classification & Notification Dispatch**

**Classification (evaluated in order)**

1. Year 2100 or later → `tba`.  
2. `release_date > date('now')` → `upcoming`.  
3. `release_date <= date('now')` OR `release_date IS NULL` → `released` (missing if unowned).

**First-sync suppression (new)**

* When a series has `last_synced_at IS NULL`, its first-pass events (`new_announcement`, `date_assigned`) are written with `delivery_status = 'suppressed'`.  
* When the entire database is empty at catalog\_sync start, all events from that run are suppressed and one summary `digest` is sent instead.

**Delivery modes (new)**

| NOTIFY\_MODE | Instant events | Digest events |
| ----- | ----- | ----- |
| instant | All | None |
| digest | None | All |
| hybrid (default) | released\_today, provider\_degraded, backup\_failed | All others |

* **Quiet hours:**  
  * Instant events created inside `QUIET_HOURS` stay `queued`.  
  * A 15-minute flush job sends them at window end.  
  * `provider_degraded` and `backup_failed` respect quiet hours; nothing in this system is urgent enough to wake anyone.  
* **Digest:**  
  * At `DIGEST_CRON`, all `queued` digest-class events are grouped by type into one payload.  
  * The digest is sent, and the constituent rows are marked `sent`.  
* **Retries:**  
  * Failed webhook calls back off exponentially up to 5 attempts.  
  * After the fifth failure the row is marked `failed` and is visible in the UI.

**Event triggers**

* `new_announcement`: an unseen volume in a tracked series.  
* `date_assigned` / `date_changed`: see Step B.11.  
* `released_today`: 07:00 daily cron.  
* `narrator_change`, `narrator_new_release`, `new_series_launch`: from matcher and scans.  
* `provider_degraded`: when a provider leaves the healthy state.  
* `backup_failed`: when backup verification fails.

  #### **Step E: Backup & Restore Verification (new)**

1. **Snapshot (daily, 03:00; was 03:30 until Session 6).**  
   * The `backup` job uses `sqlite3.Connection.backup()` (online backup API) to write `/data/backups/tracker-YYYYMMDD.db`.  
   * Never copy the live `tracker.db` file directly; under WAL, a copy without the \-wal file can be inconsistent.  
   * Snapshots older than `BACKUP_RETENTION_DAYS` are pruned.  
2. **Off-host copy.** `scripts/backup.sh` copies the newest file in `series-tracker/data/backups/` into existing daily snapshots. It does not copy `tracker.db` directly.  
3. **Verify (weekly, Sun 04:00).** The `backup_verify` job:  
   * Opens the newest snapshot read-only.  
   * Runs `PRAGMA integrity_check`.  
   * Compares row counts for authors, series, books, and owned\_items against the live database. A drop of more than 5% fails the check.  
   * Records the result in `backup_checks`.  
   * On failure, queues `backup_failed`.  
4. **Health surface.** The last verification status and age appear in the health bar. The check is red if the latest pass is more than 8 days old or failed.

   #### **Override Audit (new)**

* Every mutating API call writes one `override_audit` row per changed field. This covers series/author settings, bulk operations, locks, aliases, review decisions, ignore flags, edition preference, narrator follow, profile changes, and hygiene dismissals.  
* Setting changes record only the key name; values are always NULL.  
* Bulk operations write one row per entity, inside the same transaction as the change.

  ### **6\. Multi-Session Implementation Roadmap**

```
S1 Scaffold & ABS -> S2 Providers -> S3 Matcher -> S4 API & Jobs -> S5 Web UI -> S6 Deploy
```

  #### **Session 1: Scaffolding, Schema & ABS Sync**

* Scaffold `~/family-meal-planner/series-tracker/` (backend/, frontend/, migrations/).  
* `config.py` (pydantic-settings) parses all env variables, including `NOTIFY_MODE`, `QUIET_HOURS`, `DIGEST_CRON`, `BACKUP_RETENTION_DAYS`, `SETTINGS_ENCRYPTION_KEY`, and the CF Access variables.  
* `db.py` and the migration runner apply `001_init.sql` with the full v3 schema:  
  * `abs_profiles`, `profile_progress`, `book_narrators`, `release_date_history`.  
  * The closed `notifications_log` with `dedupe_key`.  
  * `override_audit`, `backup_checks`, `v_abs_hygiene`, and polymorphic `search_fts`.  
* Configure WAL and busy\_timeout.  
* `sync_abs.py`:  
  * Library pull.  
  * Per-profile progress loop, seeding the default profile from `ABS_API_TOKEN` on first run.  
  * Entity upsert and re-linking, and pending\_ingest reconciliation.  
* CLI verifier:  
  * Full sync of \~1,770 items in under 5s.  
  * Prints hygiene issue counts.  
  * A schema smoke test inserts and reads one row in every table.

    #### **Session 2: Provider Clients & Health Probes**

* Provider modules: audible.py (including the price/plan response groups and narrator search), hardcover.py (token bucket), apple\_books.py, abs\_community.py (circuit breaker), google\_books.py.  
* **Verify the exact Audible response group names for plan and price data against the live API** and record them in code constants.  
* Edition detection helper (publisher allowlist plus format markers).  
* Schema assertion validators. Writing `provider_health` and queueing `provider_degraded`.  
* Live test suite covering connectivity, rate-limit backoff, regional fallback, and narrator search pagination.

  #### **Session 3: Matcher, Parsers & Watchlist**

* `matcher.py`:  
  * ASIN/alt ASIN/ISBN precedence and the COALESCE(-1.0) composite dedupe.  
  * Omnibus ranges, novellas, edition-preference filtering.  
  * Fuzzy matching with needs\_review, and narrator continuity via `book_narrators`.  
  * Aliases.  
* Release-date change capture writing `release_date_history` and queueing date events.  
* Narrator new-release scan (`narrator_scan`).  
* Watchlist seeding and Series \#1 discovery.  
* Cover caching and the FTS rebuild.  
* Validation set:  
  * 5 complex Audible series (omnibus, novellas).  
  * 5 non-Audible Hardcover authors.  
  * 2 series with both standard and GraphicAudio editions.  
  * 1 book with a known date slip.

    #### **Session 4: FastAPI, Scheduler, Dispatcher & Jobs**

* **Middleware:** CF Access JWT validation on mutations, M2M secret path, and audit-writer dependency injected into every mutating route.  
* **Existing routes:**  
  * `/api/health`, `/api/providers/health`.  
  * `/api/settings` (metadata only), `PUT /api/settings/{key}`.  
  * `/api/abs/scan`, `/api/books/{id}/pending-ingest`.  
  * `/api/series/bulk`, `/api/authors/bulk`, `/api/export/overrides`.  
  * `/api/covers/{book_id}`, `/api/books/{id}/review`.  
  * Alias and lock endpoints.  
  * `/api/dashboard/stats`, `/api/search`, `/api/series`, `/api/series/{id}`.  
  * `/api/books/missing`, `/api/books/upcoming`.  
  * `/api/sync/trigger`, `/api/upstream/search`, `/api/watchlist/author|series`.  
  * `/calendar/{CALENDAR_TOKEN}.ics`.  
* **New routes:**  
  * `GET /api/books/{id}/date-history`.  
  * `GET /api/narrators`, `POST /api/narrators/{id}/follow`, `GET /api/narrators/releases` (From Followed Narrators panel).  
  * `GET/POST/DELETE /api/profiles`, `POST /api/profiles/{id}/test` (validates token via `/api/me`, stores encrypted).  
  * `GET /api/up-next?profile_id=`.  
  * `GET /api/books/deals` (Plus-included or `price_sale` set, Wanted only).  
  * `PUT /api/series/{id}/edition-preference`.  
  * `GET /api/hygiene`, `POST /api/hygiene/{abs_item_id}/dismiss`.  
  * `GET /api/audit?entity_type=&entity_id=`.  
  * `GET /api/notifications` (queued/sent/failed list), `POST /api/notifications/{id}/retry`.  
  * `GET /api/backups/status`.  
* **APScheduler jobs (TZ=America/Los\_Angeles):**

| Job | Schedule |
| ----- | ----- |
| abs\_sync | Every 6h |
| catalog\_sync | Every 24h |
| release\_check | Daily 07:00 |
| narrator\_scan | Mon 06:00 |
| digest | `DIGEST_CRON` |
| quiet-hours flush | Every 15 min |
| backup | Daily 03:00 |
| backup\_verify | Sun 04:00 |

* **Dispatcher:** dedupe\_key inserts, delivery-mode routing, quiet hours, first-sync suppression, retry/backoff, and digest assembly.

  #### **Session 5: Frontend Web UI**

React \+ Vite \+ Tailwind \+ Lucide, served statically by FastAPI.

* **Header:**  
  * FTS search.  
  * Trigger ABS Scan button.  
  * Health bar showing providers, ABS, and backup status.  
  * **Profile switcher** (new).  
* **Missing / Wanted:**  
  * Copy "Author \- Title" button.  
  * Mark Acquiring (24h) and Ignore actions.  
  * **New:** Plus and Sale badges, plus a "Deals only" filter.  
  * **New:** a "Slipped Nx" badge that opens the date-history timeline.  
* **Calendar and Upcoming:** monthly grid, pipeline, TBA panel, and "Add to Calendar."  
* **Up Next:** per-profile active-series spotlight.  
* **Series Detail Drawer:**  
  * Tracking mode, novellas, locks, aliases, and provider IDs.  
  * **New:** an edition preference selector, with non-matching editions greyed out.  
  * **New:** an audit history tab.  
* **Narrators view (new):** search, follow toggle, and a "From Followed Narrators" release panel.  
* **Hygiene tab (new):** grouped issue list with dismiss actions. It links each item to its ABS page for manual correction in ABS.  
* **Settings drawer:**  
  * Write-only key rotation with Test & Save.  
  * Export Overrides JSON.  
  * **New:** Profiles panel (add a family member and token).  
  * **New:** Notifications panel (mode, quiet hours, digest schedule, queued/failed list with retry).  
* **Bulk action bars and the Unlinked Upstream filter.**

  #### **Session 6: Deployment, Zero Trust, Backup & Git**

  yaml

```
series-tracker:
  build:
    context: ./series-tracker
    dockerfile: Dockerfile
  container_name: series-tracker
  restart: unless-stopped
  command: uvicorn backend.main:app --host 0.0.0.0 --port 8790 --workers 1
  ports:
    - "127.0.0.1:8790:8790"
  environment:
    - ABS_URL=${ABS_URL}
    - ABS_API_TOKEN=${ABS_API_TOKEN}
    - ABS_LIBRARY_ID=${ABS_LIBRARY_ID}
    - HARDCOVER_API_KEY=${HARDCOVER_API_KEY}
    - GOOGLE_BOOKS_API_KEY=${GOOGLE_BOOKS_API_KEY}
    - AUDIBLE_REGIONS=${AUDIBLE_REGIONS:-us,uk}
    - ALLOWED_LANGUAGES=${ALLOWED_LANGUAGES:-en}
    - WEBHOOK_URL=${WEBHOOK_URL}
    - NOTIFY_MODE=${NOTIFY_MODE:-hybrid}
    - QUIET_HOURS=${QUIET_HOURS:-22:00-07:00}
    - DIGEST_CRON=${DIGEST_CRON:-0 8 * * SUN}
    - CALENDAR_TOKEN=${CALENDAR_TOKEN}
    - SETTINGS_ENCRYPTION_KEY=${SETTINGS_ENCRYPTION_KEY}
    - CF_ACCESS_AUD=${CF_ACCESS_AUD}
    - CF_ACCESS_TEAM_DOMAIN=${CF_ACCESS_TEAM_DOMAIN}
    - API_WRITE_SECRET=${API_WRITE_SECRET}
    - BACKUP_RETENTION_DAYS=${BACKUP_RETENTION_DAYS:-14}
    - TZ=America/Los_Angeles
  volumes:
    - ./series-tracker/data:/data
  healthcheck:
    test: ["CMD", "python", "-c", "import urllib.request; urllib.request.urlopen('http://localhost:8790/api/health', timeout=3)"]
    interval: 30s
    timeout: 5s
    retries: 3
    start_period: 10s
```

* Tunnel route books.nobleshrew.com → series-tracker:8790, with the Bypass policy on `/calendar/*` and Family access on `/` and `/api/*`.  
* Landing tile in landing/index.html.  
* `scripts/backup.sh` copies the newest `series-tracker/data/backups/tracker-*.db`, never the live file.  
* **Restore drill:** restore one snapshot into a scratch container once, confirm the UI loads, and document the steps in the repo README.  
* Commit and push to jaross07/family-meal-planner.

  ### **7\. Phase 2: Acquisition & Staging Hooks**

* **ID.txt manifest copy.** Copies a key-value manifest (ASIN, ISBN, AUTHOR, TITLE, SERIES, POSITION) for audiobook\_stager.py and audiobook\_organizer.py.  
* **Read-only Prowlarr availability and SABnzbd dispatch.**  
  * An "Available on Usenet" badge on Wanted cards.  
  * A one-click send to the Whatbox SABnzbd audiobooks category (/home/luckycap33/files/audiobookStaging), sorted by the existing 15-minute cron.  
* **Deal-aware prioritization.** A sort option on Wanted: Plus-included first, then by sale discount.

  ### **8\. Progress & Resume Checkpoint**

* **Current status (December 15, 2026):**  
  * v3 specification complete.  
  * The v2 regressions are fixed: notifications\_log closure, dedupe\_key replacing the partial unique indexes, and COALESCE alignment in Step C.  
  * Eight features added: release-date history, followed-narrator alerts, per-family-member progress, digest/quiet hours/first-sync suppression, edition preference, Plus/sale flags, ABS hygiene report, and override audit with backup restore verification.  
* **Session 2 (December 19, 2026):** provider clients in `backend/providers/` (audible, audnexus, hardcover, apple\_books, abs\_community, google\_books with Open Library fallback), edition detection and language/abridged guardrails in `editions.py`, health probes in `backend/health.py` writing `provider_health` and queueing `provider_degraded` once per outage, offline tests in `tests/test_session2.py`, live suite in `tests/test_live_providers.py` (`RUN_LIVE_PROVIDER_TESTS=1`), CLI `python -m backend.verify_s2`.  
* **Verified live (December 19, 2026, from the VM):** `price` and `product_plans` are the right Audible groups (`plans` is rejected with 400). The UK store returns no price or plans without auth, so deal data comes from the US store. Still open: confirm the Plus `plan_name` markers against Plus-catalog titles (`verify_s2 --audible-groups` prints a sample).  
* **Live findings (December 19, 2026):** Hardcover disables `_ilike` (403), so series lookup by name uses the `search` query. The hosted abs-agg providers (provider.vito0912.de) now require a token, so they only run when `ABS_COMMUNITY_AUTH` is set; meta.audiosilo.app needs none. Audible's plan filter needs `in_plan_timestamp`, and the Plus plan is named "US Minerva".  
* **Note:** the Audible ASIN-batch endpoint rejects the `series` and `price` groups and search rejects `relationships`, so the client keeps separate group lists per call shape.  
* **Session 3 (December 19, 2026):** `matcher.py` (ASIN/alt/Hardcover/ISBN/composite/fuzzy precedence, needs\_review band, omnibus expansion, release-date history and date events, narrator continuity, owned-duplicate folding, FTS rebuild), `catalog_sync.py` (waterfall per series with backoff, deals, first-sync digest), `discovery.py` (watchlist, followed-narrator scan, Series \#1 discovery), `covers.py`, migration `002_missing_view.sql` (`v_missing_books`), CLI `python -m backend.verify_s3`. Deviations: Soundbooth Theater is not in the dramatized publisher list (it also publishes standard editions such as Dungeon Crawler Carl); narrator continuity compares against the latest owned volume's narrators; Series \#1 alerts are suppressed for launches older than 60 days. Review follow-ups: series names must match closely (bracket/article/"Series" suffix stripped, fuzz ratio ≥ 92) so "Carl" no longer matches "Dungeon Crawler Carl"; cover downloads run outside the write lock; `date_changed` fires only when the old or new date is in the future; migration `003_matcher_indexes.sql` adds ISBN, Hardcover id and alt-ASIN indexes. Price/deal checks are shelved (December 19, 2026): upserts no longer store prices, and `capture_deals` runs only with `--deals`. Laptop test on the real library (December 19, 2026) showed owned books filed under a sibling ABS series ("The Empire Trilogy" vs Audible's "Riftwar Cycle") listed as missing, so books can now belong to several series: migration `004_book_series.sql` adds `book_series` (the primary membership mirrors `books.series_id` through triggers; others come from every ABS series an item is in and from upstream listings that matched an owned book). Series-scoped matching, omnibus coverage, narrator continuity and duplicate folding use memberships, and an upstream title also matches an owned book by the same author in any series when the full title matches strictly (ratio ≥ 0.90, subtitle included, so "Magician: Apprentice" never matches "Magician: Master"). Also: titles drop series-name prefixes ("Series # 1, Ritualist") and "Arc N"; same-slot matches compare subtitle forms; unnumbered entries in a numbered series and tie-in products (role-playing games, sourcebooks) are skipped; a TBA placeholder never turns a released or owned book back into TBA, and Audible's 2200-01-01 placeholder falls back to issue_date; the verify report is built on `v_missing_books`. Second laptop pass: an upstream title at a numbered position already held by a different owned book goes to Needs review (Audible numbers the first Covenant omnibus "2"); upstream subtitles count as a title form only when they name a book number, so a contents-list subtitle cannot match one of its volumes; owned books never take a TBA placeholder date; an owned unnumbered item whose title carries the number ("The Wandering Inn, Volume 2") matches that position. Full review fixes: cross-series and fold matches require both titles to carry the same numbers ("Cradle Book 4" never merges into an owned "Cradle Book 3") and skip owned books whose own ASIN is another entry of the same listing; alerts on a folded duplicate are suppressed; unnumbered entries are dropped only once released (new announcements often arrive unnumbered); search indexes every series a book is in; the followed-narrator scan skips owned books and isolates one narrator's failure.  
* **Session 4 (December 19, 2026):** FastAPI app in `backend/main.py` with routers in `backend/api/` (system, profiles, library), Cloudflare Access JWT check plus `X-Api-Write-Secret` for machine calls in `auth.py` (writes are refused with 503 when neither is configured), field-level audit in `audit.py`, UI-rotated settings stored encrypted in `app_settings` and layered over .env by `settings_store.py`, dispatcher (`dispatcher.py`: instant/digest/hybrid routing, quiet hours, exponential retry up to 5 attempts, Discord/Pushover/ntfy formats, webhook URL never logged), jobs and APScheduler wiring (`jobs.py`, `scheduler.py`; backup with the SQLite backup API and weekly verify), iCal feed in `calendar_ics.py`, migration `005_dispatcher.sql` (retry and digest columns on `notifications_log`). Extra: a `health` job every 6 hours. Tests in `tests/test_session4.py`. Laptop test on the real library (December 19, 2026) passed (656 series, 1743 items, every job). From it: the health check reports "busy" instead of failing while a long sync writes; and owning the other edition now counts as owning a book (Justin's rule): migration `006_edition_coverage.sql` adds `books.covered_by_edition`, kept by `edition_coverage.py`, and `v_missing_books` leaves covered rows out. A split dramatized release ("Part 1 of 2", GraphicAudio's "(1 of 5)") counts only when every part is owned; series set to `both` hide nothing.  
* **Phase 1.5 (December 20, 2026):** Session 3 leftovers and a sign-in page. Migration `009_series_links.sql`: when a book's main series changes, the old one stays as a secondary `book_series` link (source `abs` for ABS books, so the ABS sync drops it once ABS no longer lists the book there; `provider` otherwise); `v_missing_books` wants a book through any tracked series it belongs to (main series first) and reports it as `wanted_series_id` / `series_title` / `wanted_sequence`, which the API's per-series counts and filters use. The ABS sync now follows ABS corrections: a series-less book takes the series ABS gives it, an ABS book moves when ABS no longer lists it in its old main series (the item's own first series is its main one), and books and series move to an author corrected in ABS (a provider's book only when the item's ABS author changed since the last sync; a series only when none of its ABS books still lists the old author); an author left empty is removed and its follow carried over. Sign-in (`backend/login.py`, migration `010_login_sessions.sql`): the page checks the username and password with ABS `POST /login`, ends that ABS session, and sets the tracker's own HttpOnly session cookie (SHA-256 stored, 30 days, rechecked against ABS hourly); every `/api` route but `/api/auth/*` and `/api/health` needs it (or the write secret); 5 failed tries per client or username in 15 minutes are refused before ABS sees them. One shared list for everyone; Hygiene and Settings are for ABS root/admin only (Justin's choice). `LOGIN_REQUIRED=false` restores Access-only.
* **Phase 2, part 1 (December 21, 2026):** Usenet availability and send to SABnzbd. `backend/providers/prowlarr.py` searches Prowlarr's Usenet indexers only (`indexerIds=-2`) in the audiobook category (3030); `backend/providers/sabnzbd.py` uploads the NZB (`mode=addfile`) into `SABNZBD_CATEGORY`, so SABnzbd never needs to reach Prowlarr; Prowlarr's API key is stripped from stored download links and added back only for Prowlarr's own host. `backend/availability.py` matches releases (every main-title word with the same numbers, plus the author's surname or the series name; ebooks, abridged and other-edition releases dropped), runs the on-demand check and the nightly `usenet_sweep` (03:05, inside the no-deploy window; at most `USENET_SWEEP_PER_NIGHT` books, never-checked first, none within `USENET_RECHECK_DAYS`, 15 s apart, stops after 3 errors in a row). Migration `012_availability.sql` (`availability_checks`, `availability_hits`, `availability_sends`) has a `source` column so the MyAnonamouse search (link only) can be added later. Only ABS admins send; a send marks the book Acquiring. Prowlarr and SABnzbd join the provider health checks when their URLs are set. UI: "On Usenet" badge and panel on Missing and the series drawer, "On Usenet only" filter.
* **Immediate next action:** start Session 1\.  
  * Scaffold the workspace.  
  * Write `migrations/001_init.sql` with the full v3 schema.  
  * Configure aiosqlite (WAL, busy\_timeout, single worker).  
  * Wire the root .env with the new variables.  
  * Implement `sync_abs.py` with the per-profile progress loop.

    

