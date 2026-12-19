-- Session 3 follow-up: a book can belong to more than one series.
--
-- books.series_id stays the book's primary series (where it was first placed). book_series
-- lists every membership, the primary one included, so series-scoped work (matching, omnibus
-- coverage, narrator continuity, the Missing view) sees books filed under a sibling series:
-- e.g. "Daughter of the Empire" is in both "The Empire Trilogy" and Audible's "Riftwar Cycle".
--
--   is_primary = 1  mirrors books.series_id / sequence (kept in step by the triggers below)
--   source          primary | abs (another ABS series of the item) | provider (an upstream series
--                   listing matched an owned book from another series) | manual
--   sequence_num    the book's position in *that* series

CREATE TABLE book_series (
    book_id TEXT NOT NULL REFERENCES books(id) ON DELETE CASCADE,
    series_id TEXT NOT NULL REFERENCES series(id) ON DELETE CASCADE,
    sequence TEXT,
    sequence_num REAL,
    is_primary INTEGER NOT NULL DEFAULT 0,
    source TEXT NOT NULL DEFAULT 'provider' CHECK (source IN ('primary', 'abs', 'provider', 'manual')),
    created_at DATETIME DEFAULT CURRENT_TIMESTAMP,
    PRIMARY KEY (book_id, series_id)
);
CREATE INDEX idx_book_series_series ON book_series(series_id, sequence_num);

INSERT INTO book_series (book_id, series_id, sequence, sequence_num, is_primary, source)
SELECT id, series_id, sequence, COALESCE(manual_sequence, sequence_num), 1, 'primary'
FROM books WHERE series_id IS NOT NULL;

CREATE TRIGGER trg_books_series_insert AFTER INSERT ON books
WHEN NEW.series_id IS NOT NULL
BEGIN
    INSERT INTO book_series (book_id, series_id, sequence, sequence_num, is_primary, source)
    VALUES (NEW.id, NEW.series_id, NEW.sequence, COALESCE(NEW.manual_sequence, NEW.sequence_num), 1, 'primary')
    ON CONFLICT (book_id, series_id) DO UPDATE SET
        sequence = excluded.sequence, sequence_num = excluded.sequence_num, is_primary = 1, source = 'primary';
END;

CREATE TRIGGER trg_books_series_update AFTER UPDATE OF series_id, sequence, sequence_num, manual_sequence ON books
BEGIN
    DELETE FROM book_series
    WHERE book_id = NEW.id AND is_primary = 1 AND (NEW.series_id IS NULL OR series_id <> NEW.series_id);
    INSERT INTO book_series (book_id, series_id, sequence, sequence_num, is_primary, source)
    SELECT NEW.id, NEW.series_id, NEW.sequence, COALESCE(NEW.manual_sequence, NEW.sequence_num), 1, 'primary'
    WHERE NEW.series_id IS NOT NULL
    ON CONFLICT (book_id, series_id) DO UPDATE SET
        sequence = excluded.sequence, sequence_num = excluded.sequence_num, is_primary = 1, source = 'primary';
END;

-- Missing view: a book is hidden when its primary series is ignored; it is also hidden when it
-- is owned (unchanged). Unnumbered companion titles in a numbered series stay out (see catalog
-- sync), so the view itself only gains the membership-aware series list for the UI.
DROP VIEW IF EXISTS v_missing_books;
CREATE VIEW v_missing_books AS
SELECT
    b.*,
    COALESCE(b.manual_sequence, b.sequence_num) AS effective_sequence,
    s.title AS series_title,
    s.tracking_mode,
    s.edition_preference,
    a.name AS author_name,
    (SELECT group_concat(s2.title, ' | ') FROM book_series bs2 JOIN series s2 ON s2.id = bs2.series_id
      WHERE bs2.book_id = b.id) AS all_series
FROM books b
JOIN series s ON s.id = b.series_id
JOIN authors a ON a.id = b.author_id
WHERE b.ownership_status = 'missing'
  AND b.match_confidence <> 'needs_review'
  AND b.is_omnibus = 0
  AND s.tracking_mode <> 'ignored'
  AND a.ignored = 0
  AND (s.edition_preference = 'both' OR b.edition_type = s.edition_preference)
  AND (
        s.include_novellas = 1
        OR COALESCE(b.manual_sequence, b.sequence_num) IS NULL
        OR COALESCE(b.manual_sequence, b.sequence_num) = CAST(COALESCE(b.manual_sequence, b.sequence_num) AS INTEGER)
      )
  AND (
        s.tracking_mode <> 'future_only'
        OR b.release_status <> 'released'
        OR b.release_date > date(s.created_at)
      );
