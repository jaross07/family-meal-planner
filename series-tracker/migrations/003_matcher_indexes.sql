-- Session 3 review: indexes for the matcher's per-book lookups (find_match).
CREATE INDEX idx_books_isbn ON books(isbn) WHERE isbn IS NOT NULL;
CREATE INDEX idx_books_hardcover_id ON books(hardcover_book_id) WHERE hardcover_book_id IS NOT NULL;
-- Partial index on rows that have alternate ASINs. The lookup itself (json_each, exact match)
-- cannot use it, but it keeps rows without alternates out of a scan of this column.
CREATE INDEX idx_books_alt_asins ON books(alt_asins_json) WHERE alt_asins_json IS NOT NULL;
