-- Removal list (December 20, 2026): anyone signed in can mark an owned book, or a whole series, as no
-- longer wanted so an admin can take it off the server and free space (backend/removals.py).
-- Everyone sees the list and can say "I still want this"; only ABS admins keep, remove or delete.

CREATE TABLE removal_requests (
    id TEXT PRIMARY KEY,
    kind TEXT NOT NULL CHECK (kind IN ('book', 'series')),
    book_id TEXT REFERENCES books(id) ON DELETE CASCADE,
    series_id TEXT REFERENCES series(id) ON DELETE CASCADE,
    requested_by TEXT NOT NULL,                -- tracker username (the ABS username when signed in)
    note TEXT,
    status TEXT NOT NULL DEFAULT 'open' CHECK (status IN ('open', 'kept', 'removed', 'withdrawn')),
    -- The library items the request covered when it was decided, so a removed series still lists
    -- what was deleted after the books lost their ABS link. JSON [{abs_item_id, title, size_bytes}].
    items_json TEXT,
    created_at DATETIME DEFAULT CURRENT_TIMESTAMP,
    decided_by TEXT,
    decided_at DATETIME,
    CHECK ((kind = 'book' AND book_id IS NOT NULL) OR (kind = 'series' AND series_id IS NOT NULL))
);
CREATE INDEX idx_removal_status ON removal_requests(status, created_at);
-- One open request per book or series.
CREATE UNIQUE INDEX idx_removal_open_book ON removal_requests(book_id) WHERE status = 'open' AND kind = 'book';
CREATE UNIQUE INDEX idx_removal_open_series ON removal_requests(series_id) WHERE status = 'open' AND kind = 'series';

-- "I still want this" from someone other than the person who asked.
CREATE TABLE removal_objections (
    request_id TEXT NOT NULL REFERENCES removal_requests(id) ON DELETE CASCADE,
    username TEXT NOT NULL,
    created_at DATETIME DEFAULT CURRENT_TIMESTAMP,
    PRIMARY KEY (request_id, username)
);

-- Every ABS user's listening progress (admin API: /api/users and /api/users/:id), refreshed by the
-- ABS sync and before the removal list is shown. Unlike profile_progress this needs no per-user
-- token, so it covers every account. Rows outlive a deleted library item on purpose.
CREATE TABLE abs_user_progress (
    abs_user_id TEXT NOT NULL,
    username TEXT NOT NULL,
    abs_item_id TEXT NOT NULL,
    progress REAL NOT NULL DEFAULT 0,
    is_finished INTEGER NOT NULL DEFAULT 0,
    last_update INTEGER,                       -- ABS epoch ms
    PRIMARY KEY (abs_user_id, abs_item_id)
);
CREATE INDEX idx_abs_user_progress_item ON abs_user_progress(abs_item_id);

-- Library item size, for the space a removal frees.
ALTER TABLE owned_items ADD COLUMN size_bytes INTEGER;
