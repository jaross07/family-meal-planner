-- MyAnonamouse errors (December 27, 2026). backend/mam.py.
-- mam_state only holds the current error and forgets it at the next good answer. This keeps them, so
-- a failed early-morning look can still be explained later. Pruned after 90 days.
CREATE TABLE mam_errors (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    occurred_at DATETIME NOT NULL,
    kind TEXT NOT NULL,                        -- as in mam_requests: 'rolling', 'recent', 'manual', 'test'
    http_status INTEGER,                       -- NULL when no answer came, or nothing was sent
    message TEXT NOT NULL
);
