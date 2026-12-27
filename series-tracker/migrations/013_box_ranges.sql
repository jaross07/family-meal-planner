-- Box sets set by hand (December 27, 2026): "this holds books 1 to 4" for a set whose title and
-- number don't say. omnibus_locked = 1 means a person set is_omnibus / omnibus_start / omnibus_end
-- in the series drawer, so the ABS sync and the matcher leave them alone.
ALTER TABLE books ADD COLUMN omnibus_locked INTEGER NOT NULL DEFAULT 0;
