-- Phase 2 (December 21, 2026): where a wanted book can be found. backend/availability.py.
--
-- One shape for every source, so MyAnonamouse can slot in later next to Usenet: a check per book
-- and source, the matching releases it found, and what was sent to a download client.
-- Sources: 'usenet' (Prowlarr's Usenet indexers, sent to SABnzbd by an admin). 'mam' is planned
-- (link only, no send); see BACKLOG.md.

-- The last search for a book in one source, so the nightly sweep can take the oldest first.
CREATE TABLE availability_checks (
    book_id TEXT NOT NULL REFERENCES books(id) ON DELETE CASCADE,
    source TEXT NOT NULL,
    checked_at DATETIME NOT NULL,
    query TEXT,
    status TEXT NOT NULL CHECK (status IN ('found', 'none', 'error')),
    result_count INTEGER NOT NULL DEFAULT 0,   -- releases the source returned, before matching
    match_count INTEGER NOT NULL DEFAULT 0,    -- releases kept as matching this book
    error TEXT,
    PRIMARY KEY (book_id, source)
);
CREATE INDEX idx_availability_checks_age ON availability_checks(source, checked_at);

-- Releases that matched the book at its last check (replaced on every check).
-- download_url never holds an API key: the key is added again when the file is fetched.
CREATE TABLE availability_hits (
    book_id TEXT NOT NULL REFERENCES books(id) ON DELETE CASCADE,
    source TEXT NOT NULL,
    guid TEXT NOT NULL,
    title TEXT NOT NULL,
    indexer TEXT,
    indexer_id INTEGER,
    size_bytes INTEGER,
    publish_date TEXT,
    grabs INTEGER,
    score REAL NOT NULL,
    info_url TEXT,
    download_url TEXT,
    found_at DATETIME DEFAULT CURRENT_TIMESTAMP,
    PRIMARY KEY (book_id, source, guid)
);

-- Releases sent to a download client.
CREATE TABLE availability_sends (
    id TEXT PRIMARY KEY,
    book_id TEXT REFERENCES books(id) ON DELETE SET NULL,
    source TEXT NOT NULL,
    guid TEXT NOT NULL,
    title TEXT NOT NULL,
    client TEXT NOT NULL,                      -- 'sabnzbd'
    client_job_id TEXT,                        -- SABnzbd nzo_id
    sent_by TEXT NOT NULL,
    sent_at DATETIME DEFAULT CURRENT_TIMESTAMP,
    status TEXT NOT NULL CHECK (status IN ('sent', 'failed')),
    error TEXT
);
CREATE INDEX idx_availability_sends_book ON availability_sends(book_id, sent_at);
