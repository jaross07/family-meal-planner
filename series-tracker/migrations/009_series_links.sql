-- Phase 1.5 (December 20, 2026): two Session 3 leftovers.
--
-- 1. A book keeps its old series link when its main series changes. The 004 trigger deleted the
--    old primary book_series row; now it becomes a secondary membership (source 'abs' for books
--    that came from ABS, so the ABS sync drops it once ABS no longer lists the book there, else
--    'provider'). Its position in the old series is kept.
--
-- 2. A book whose main series is ignored still shows when another series it belongs to is
--    tracked. v_missing_books checks every membership (main series first) and reports the series
--    the book is wanted in as wanted_series_id / series_title / wanted_sequence. books.series_id
--    (in b.*) is still the main series; per-series counts and filters use wanted_series_id.
--    effective_sequence is the position in that series (book_series.sequence_num, which for the
--    main series already mirrors COALESCE(manual_sequence, sequence_num)).

DROP TRIGGER IF EXISTS trg_books_series_update;
CREATE TRIGGER trg_books_series_update AFTER UPDATE OF series_id, sequence, sequence_num, manual_sequence ON books
BEGIN
    UPDATE book_series
    SET is_primary = 0,
        source = CASE WHEN NEW.source_provider = 'abs' THEN 'abs' ELSE 'provider' END
    WHERE book_id = NEW.id AND is_primary = 1 AND (NEW.series_id IS NULL OR series_id <> NEW.series_id);
    INSERT INTO book_series (book_id, series_id, sequence, sequence_num, is_primary, source)
    SELECT NEW.id, NEW.series_id, NEW.sequence, COALESCE(NEW.manual_sequence, NEW.sequence_num), 1, 'primary'
    WHERE NEW.series_id IS NOT NULL
    ON CONFLICT (book_id, series_id) DO UPDATE SET
        sequence = excluded.sequence, sequence_num = excluded.sequence_num, is_primary = 1, source = 'primary';
END;

DROP VIEW IF EXISTS v_missing_books;
CREATE VIEW v_missing_books AS
SELECT
    b.*,
    CASE WHEN w.series_id IS NOT NULL THEN w.sequence_num
         ELSE COALESCE(b.manual_sequence, b.sequence_num) END AS effective_sequence,
    w.series_id AS wanted_series_id,
    CASE WHEN w.series_id IS NOT NULL THEN w.sequence ELSE b.sequence END AS wanted_sequence,
    s.title AS series_title,
    s.tracking_mode,
    s.edition_preference,
    a.name AS author_name,
    (SELECT group_concat(s2.title, ' | ') FROM book_series bs2 JOIN series s2 ON s2.id = bs2.series_id
      WHERE bs2.book_id = b.id) AS all_series
FROM books b
JOIN authors a ON a.id = b.author_id
LEFT JOIN book_series w ON w.book_id = b.id AND w.series_id = (
    SELECT bs.series_id
    FROM book_series bs JOIN series s3 ON s3.id = bs.series_id
    WHERE bs.book_id = b.id
      AND s3.tracking_mode <> 'ignored'
      AND (s3.edition_preference = 'both' OR b.edition_type = s3.edition_preference)
      AND (
            s3.include_novellas = 1
            OR bs.sequence_num IS NULL
            OR bs.sequence_num = CAST(bs.sequence_num AS INTEGER)
          )
      AND (
            s3.tracking_mode <> 'future_only'
            OR b.release_status <> 'released'
            OR b.release_date > date(s3.created_at)
          )
    ORDER BY bs.is_primary DESC, bs.created_at, bs.series_id
    LIMIT 1
)
LEFT JOIN series s ON s.id = w.series_id
WHERE b.ownership_status = 'missing'
  AND b.match_confidence <> 'needs_review'
  AND b.is_omnibus = 0
  AND b.covered_by_edition = 0
  AND a.ignored = 0
  AND (
        w.series_id IS NOT NULL
        OR (b.series_id IS NULL AND (b.watched = 1 OR (a.watch_new_series = 1 AND b.edition_type = 'standard')))
      );
