-- Session 3: the Missing / Upcoming / TBA candidate set in one place, so the API (Session 4) and
-- the UI only add the bucket filter (release_status) on top.
--
-- Rules (PLAN_V3 Step C):
--   * only books in a series (narrator-scan finds outside tracked series stay out);
--   * series not ignored, author not ignored, book not owned / ignored;
--   * needs_review rows wait for a decision;
--   * omnibus rows are never "wanted" (the individual volumes are);
--   * include_novellas = 0 hides decimal sequences (2.5);
--   * edition_preference other than 'both' hides the other edition type;
--   * future_only keeps only books released after the series was added, plus upcoming/TBA.
CREATE VIEW v_missing_books AS
SELECT
    b.*,
    COALESCE(b.manual_sequence, b.sequence_num) AS effective_sequence,
    s.title AS series_title,
    s.tracking_mode,
    s.edition_preference,
    a.name AS author_name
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
