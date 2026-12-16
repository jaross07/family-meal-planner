-- Audiobook Series Tracker v3 initial schema (Section 4 of PLAN_V3.md)

CREATE TABLE IF NOT EXISTS schema_migrations (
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

-- Family listening profiles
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
    edition_preference TEXT NOT NULL DEFAULT 'standard' CHECK (edition_preference IN ('standard', 'dramatized', 'both')),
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
    last_scanned_at DATETIME,                  -- narrator new-release scan watermark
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
    publisher TEXT,                            -- drives edition_type detection
    edition_type TEXT NOT NULL DEFAULT 'standard' CHECK (edition_type IN ('standard', 'dramatized')),
    source_provider TEXT NOT NULL CHECK (source_provider IN ('abs', 'audible', 'hardcover', 'apple_books', 'abs_community', 'google_books')),
    release_date DATE,
    release_status TEXT NOT NULL DEFAULT 'released' CHECK (release_status IN ('released', 'upcoming', 'tba')),
    ownership_status TEXT NOT NULL DEFAULT 'missing' CHECK (ownership_status IN ('owned', 'owned_via_omnibus', 'pending_ingest', 'missing', 'ignored')),
    pending_ingest_at DATETIME,
    match_confidence TEXT NOT NULL DEFAULT 'exact' CHECK (match_confidence IN ('exact', 'range', 'fuzzy', 'needs_review')),
    abs_item_id TEXT,
    cover_path TEXT,
    narrator_mismatch INTEGER NOT NULL DEFAULT 0,
    audible_plus INTEGER,                      -- NULL unknown, 0 no, 1 included
    price_list REAL,
    price_sale REAL,                           -- NULL when not discounted
    price_currency TEXT,                       -- primary AUDIBLE_REGIONS entry
    price_checked_at DATETIME,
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

-- Many-to-many narrators
CREATE TABLE book_narrators (
    book_id TEXT NOT NULL REFERENCES books(id) ON DELETE CASCADE,
    narrator_id TEXT NOT NULL REFERENCES narrators(id) ON DELETE CASCADE,
    PRIMARY KEY (book_id, narrator_id)
);
CREATE INDEX idx_book_narrators_narrator ON book_narrators(narrator_id);

-- Release-date change history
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

-- Per-profile listening progress
CREATE TABLE profile_progress (
    profile_id TEXT NOT NULL REFERENCES abs_profiles(id) ON DELETE CASCADE,
    abs_item_id TEXT NOT NULL REFERENCES owned_items(abs_item_id) ON DELETE CASCADE,
    progress REAL NOT NULL DEFAULT 0,          -- 0.0 to 1.0
    is_finished INTEGER NOT NULL DEFAULT 0,
    last_listened_at INTEGER,                  -- ABS epoch ms
    PRIMARY KEY (profile_id, abs_item_id)
);
CREATE INDEX idx_progress_active ON profile_progress(profile_id, is_finished, last_listened_at);

-- Notifications (closed statement, dedupe_key replaces partial indexes)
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

-- Override audit log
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

-- Backup verification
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
