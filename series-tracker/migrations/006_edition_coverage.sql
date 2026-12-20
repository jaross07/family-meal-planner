-- Owning another edition counts as owning the book (December 19, 2026): a missing edition whose
-- other edition is fully owned (every part, for split dramatized releases) is left out of
-- v_missing_books. backend/edition_coverage.py keeps covered_by_edition up to date.
ALTER TABLE books ADD COLUMN covered_by_edition INTEGER NOT NULL DEFAULT 0;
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
  AND b.covered_by_edition = 0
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
