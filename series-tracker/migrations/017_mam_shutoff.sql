-- MyAnonamouse shutoff (December 27, 2026). backend/mam.py.
-- What an error counts as: 'failed' (6 in 48 hours turn the search off), 'serious' (2 do: a refused
-- session, or being told to slow down), or NULL for one that doesn't count: a key test, a look that
-- was skipped or cut short without a failed request, and anything from before this migration.
ALTER TABLE mam_errors ADD COLUMN severity TEXT CHECK (severity IN ('failed', 'serious'));
