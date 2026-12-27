-- Usenet matching gaps (December 27, 2026). backend/availability.py.

-- The book's length from Audible (runtime_length_min), so a release far too small for it can be
-- flagged as cut short. NULL when no provider gave one.
ALTER TABLE books ADD COLUMN runtime_minutes INTEGER;

-- Which version of the matching rules made a check (availability.RULES_VERSION). A Usenet "none"
-- made by older rules is searched again on the next sweep instead of waiting out the recheck days.
ALTER TABLE availability_checks ADD COLUMN rules_version INTEGER NOT NULL DEFAULT 0;
