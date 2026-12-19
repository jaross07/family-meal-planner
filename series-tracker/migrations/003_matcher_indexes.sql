-- Session 3 review: indexes for the matcher's per-book lookups (find_match).
CREATE INDEX idx_books_isbn ON books(isbn) WHERE isbn IS NOT NULL;
CREATE INDEX idx_books_hardcover_id ON books(hardcover_book_id) WHERE hardcover_book_id IS NOT NULL;
-- Partial index so the alternate-ASIN LIKE only scans rows that have alternates.
CREATE INDEX idx_books_alt_asins ON books(alt_asins_json) WHERE alt_asins_json IS NOT NULL;
