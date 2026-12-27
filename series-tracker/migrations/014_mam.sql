-- MyAnonamouse search (December 27, 2026). backend/mam.py.
-- Checks and hits go in the availability tables (012) with source 'mam'.

-- Every request sent to MyAnonamouse, so the daily limit holds across restarts. Pruned after 30 days.
CREATE TABLE mam_requests (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    kind TEXT NOT NULL,                        -- 'rolling', 'recent', 'manual', 'test'
    requested_at DATETIME NOT NULL
);
CREATE INDEX idx_mam_requests_at ON mam_requests(requested_at);

-- Small facts to remember: the last scan of new uploads, the last answer, and any pause after an error.
CREATE TABLE mam_state (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL
);
