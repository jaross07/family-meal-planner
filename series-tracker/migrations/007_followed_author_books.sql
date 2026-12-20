-- Followed authors (December 20, 2026): a book by an author with watch_new_series = 1 that is in no
-- series yet (an announced standalone such as Will Wight's "Overworld") is wanted like a series
-- book, so it shows in Missing / Upcoming and on the calendar. Discovery only stores such books when
-- they are recent or upcoming, in the standard edition. Series books keep the rules of 006.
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
LEFT JOIN series s ON s.id = b.series_id
JOIN authors a ON a.id = b.author_id
WHERE b.ownership_status = 'missing'
  AND b.match_confidence <> 'needs_review'
  AND b.is_omnibus = 0
  AND b.covered_by_edition = 0
  AND a.ignored = 0
  AND (
        (b.series_id IS NULL AND a.watch_new_series = 1 AND b.edition_type = 'standard')
        OR (
            s.id IS NOT NULL
            AND s.tracking_mode <> 'ignored'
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
                )
        )
      );
