"""Track a book from a pasted link, and keep series-less wanted books up to date.

* :func:`asin_from_link` reads the Audible ID from an Audible or Amazon product link (any region)
  or a bare ASIN. :func:`resolve_link` also takes Hardcover and Goodreads book links: Hardcover's
  audio edition gives the ASIN when it has one; otherwise (and for Goodreads, read from its page)
  the book is found on Audible by title and author.
* :func:`watch_book` looks the ASIN up on Audible. A book in a series starts tracking that series
  (the caller fills it in with a one-series catalog sync); a book in no series is stored
  series-less with ``watched = 1``, which makes it wanted (migration 008) without following its
  author.
* :func:`refresh_standalones` runs with the nightly catalog job: series-less wanted books (watched
  ones and followed authors' announcements) get their release dates refreshed, and a book Audible
  has since put in a series moves into it, the series being tracked from then on.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from datetime import date
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlsplit

import aiosqlite
import httpx

from backend.config import Settings, get_settings
from backend.db import get_write_lock, init_db, open_db
from backend.discovery import add_watch_series, upsert_standalone
from backend.edition_coverage import part_info
from backend.matcher import (
    FUZZY_CROSS_SERIES,
    MatchContext,
    SeriesInfo,
    capture_release_date,
    strict_title_ratio,
    upsert_upstream_book,
)
from backend.normalize import normalize_text
from backend.providers.audible import AudibleProvider
from backend.providers.base import ProviderError
from backend.providers.goodreads import GoodreadsProvider
from backend.providers.hardcover import HardcoverProvider
from backend.providers.models import ProviderBook

_ASIN_RE = re.compile(r"^[A-Z0-9]{10}$")
_HOST_RE = re.compile(r"(^|\.)(audible|amazon)\.[a-z]{2,3}(\.[a-z]{2})?$")
_HARDCOVER_RE = re.compile(r"^/books/([a-z0-9][a-z0-9-]*)", re.I)
_GOODREADS_RE = re.compile(r"^/(?:[a-z]{2}/)?book/show/(\d+)(?:[-.]([^/?#]+))?", re.I)
# Path segments that come right before the ID: /pd/<slug>/<ASIN>, /pd/<ASIN>, /dp/<ASIN>,
# /gp/product/<ASIN>, /ac/<ASIN>.
_MARKERS = {"pd", "dp", "product", "ac"}


class LinkError(ValueError):
    """The text is not an Audible/Amazon link or ASIN we can read."""


def asin_from_link(text: str) -> str:
    raw = (text or "").strip()
    if _ASIN_RE.match(raw.upper()) and raw.isalnum():
        return raw.upper()
    url = raw if "://" in raw else f"https://{raw}"
    parts = urlsplit(url)
    host = (parts.hostname or "").lower()
    if not _HOST_RE.search(host):
        raise LinkError("Paste an Audible or Amazon link, or an Audible book ID like B0HW9GV2SG.")
    for key in ("asin", "ASIN"):
        for value in parse_qs(parts.query).get(key, []):
            if _ASIN_RE.match(value.upper()):
                return value.upper()
    segments = [s for s in parts.path.split("/") if s]
    markers = [i for i, seg in enumerate(segments) if seg.lower() in _MARKERS]
    tail = segments[markers[0] + 1:] if markers else segments
    candidates = [seg.upper() for seg in tail if _ASIN_RE.match(seg.upper()) and any(c.isdigit() for c in seg)]
    if not candidates:
        raise LinkError("That link has no book ID in it. Open the book's own page and copy that link.")
    return candidates[-1]


@dataclass
class ParsedLink:
    kind: str  # asin | hardcover | goodreads
    value: str  # ASIN, Hardcover slug or Goodreads book id
    title_hint: str | None = None  # Goodreads: the title words in the link


def parse_link(text: str) -> ParsedLink:
    raw = (text or "").strip()
    url = raw if "://" in raw else f"https://{raw}"
    parts = urlsplit(url)
    host = (parts.hostname or "").lower()
    if host in ("hardcover.app", "www.hardcover.app"):
        match = _HARDCOVER_RE.match(parts.path)
        if not match:
            raise LinkError("That Hardcover link isn't a book page. Open the book and copy its link.")
        return ParsedLink("hardcover", match.group(1).lower())
    if host in ("goodreads.com", "www.goodreads.com", "m.goodreads.com"):
        match = _GOODREADS_RE.match(parts.path)
        if not match:
            raise LinkError("That Goodreads link isn't a book page. Open the book and copy its link.")
        hint = re.sub(r"[_\-]+", " ", match.group(2) or "").strip() or None
        return ParsedLink("goodreads", match.group(1), hint)
    return ParsedLink("asin", asin_from_link(raw))


def _best_audible_hit(hits: list[ProviderBook], title: str, authors: list[str]) -> ProviderBook | None:
    """The standard, complete edition whose title matches (word order counts) by one of the authors."""
    wanted = {normalize_text(a) for a in authors if a}
    best: ProviderBook | None = None
    best_score = 0.0
    for hit in hits:
        if wanted and not wanted & {normalize_text(a) for a in hit.authors}:
            continue
        if hit.edition_type != "standard" or part_info(hit.title) != (None, None):
            continue
        score = strict_title_ratio(hit.title, title)
        if score > best_score:
            best, best_score = hit, score
    return best if best is not None and best_score >= FUZZY_CROSS_SERIES else None


def _short_titles(title: str) -> list[str]:
    """The title, then shorter forms: "The Hobbit, or There and Back Again" -> "The Hobbit";
    "Piranesi: A Novel" -> "Piranesi"."""
    forms = [title]
    for sep in (", or ", " or, ", ":", " - "):
        head = title.split(sep, 1)[0].strip()
        if head and head != title and head not in forms:
            forms.append(head)
    return forms


async def find_on_audible(audible: AudibleProvider, title: str, authors: list[str]) -> ProviderBook | None:
    hit = None
    for form in _short_titles(title):
        hit = _best_audible_hit(await audible.search(keywords=form, author=authors[0] if authors else None),
                                form, authors)
        if hit is None and authors:
            hit = _best_audible_hit(await audible.search(keywords=f"{form} {authors[0]}"), form, authors)
        if hit is not None:
            break
    if hit is None or not hit.asin:
        return None
    return await audible.get_product(hit.asin) or hit


NOT_FOUND_ELSEWHERE = ("Couldn't find the audiobook of that book on Audible. Paste the Audible link "
                       "instead.")


async def resolve_link(
    link: ParsedLink, audible: AudibleProvider, hardcover_key: str = "",
    transport: httpx.AsyncBaseTransport | None = None,
) -> tuple[ProviderBook | None, bool]:
    """(the Audible product a link points to or None, sure). ``sure`` is False when the match was
    made by title alone (no author known): the caller asks before tracking it, since a common
    title can belong to someone else's book. Raises LinkError for setup or page problems."""
    if link.kind == "asin":
        return await audible.get_product(link.value), True
    if link.kind == "hardcover":
        if not hardcover_key:
            raise LinkError("Hardcover links need the Hardcover API key. Add it under Settings > Keys.")
        hardcover = HardcoverProvider(hardcover_key, transport=transport)
        try:
            book = await hardcover.get_book_by_slug(link.value)
        finally:
            await hardcover.aclose()
        if book is None:
            raise LookupError("Hardcover has no book at that link.")
        found = None
        for asin in book.provider_ids.get("audio_asins") or ([book.asin] if book.asin else []):
            product = await audible.get_product(asin)
            if product is not None and product.edition_type == "standard" and part_info(product.title) == (None, None):
                return product, True
            found = found or product
        # No audio edition on Hardcover, or its newest one is a dramatized/split release: look for
        # the regular edition, keeping Hardcover's own pick if Audible has nothing better.
        return (await find_on_audible(audible, book.title, book.authors) or found), bool(book.authors)
    goodreads = GoodreadsProvider(transport=transport)
    try:
        page = await goodreads.get_book(link.value)
    except ProviderError:
        page = None  # Goodreads often refuses automated requests: fall back to the link's own words
    finally:
        await goodreads.aclose()
    if page is not None:
        return await find_on_audible(audible, page.title, page.authors), bool(page.authors)
    if link.title_hint:
        return await find_on_audible(audible, link.title_hint, []), False
    raise LinkError("Goodreads didn't let the tracker read that page. Paste the Audible link instead.")


@dataclass
class WatchResult:
    kind: str  # series | book
    book_id: str | None
    author_id: str | None
    title: str
    series_id: str | None = None
    series_title: str | None = None
    owned: bool = False


async def _one(conn: aiosqlite.Connection, sql: str, params: tuple[Any, ...]) -> aiosqlite.Row | None:
    cursor = await conn.execute(sql, params)
    row = await cursor.fetchone()
    await cursor.close()
    return row


async def _place_in_series(conn: aiosqlite.Connection, book: ProviderBook, ctx: MatchContext) -> tuple[str, str, str]:
    """Track the book's (primary) series and put the book in it. Returns (series_id, title, book_id)."""
    ref = book.primary_series
    assert ref is not None and ref.name
    series_id = await add_watch_series(conn, ref.name, book.authors[0], ref.provider_series_id)
    row = await _one(conn, "SELECT * FROM series WHERE id = ?", (series_id,))
    assert row is not None
    info = SeriesInfo(series_id, row["title"], row["author_id"], row["tracking_mode"], row["edition_preference"],
                      row["last_synced_at"] is None)
    upserted = await upsert_upstream_book(conn, info, book, ref.sequence, ctx)
    return series_id, row["title"], upserted.book_id


NOT_ON_AUDIBLE = ("Audible doesn't list an audiobook with that ID. For a Kindle or print page, or an ISBN, "
                  "open the Audible edition and paste that link instead.")


async def watch_book(conn: aiosqlite.Connection, book: ProviderBook, today: date) -> WatchResult:
    """Start tracking a looked-up book (the caller holds the write lock and commits)."""
    if not book.authors:
        raise LookupError("Audible lists no author for that book, so it can't be tracked.")
    ctx = MatchContext(today=today)
    if book.primary_series is not None and book.primary_series.name:
        series_id, series_title, book_id = await _place_in_series(conn, book, ctx)
        row = await _one(conn, "SELECT author_id, ownership_status FROM books WHERE id = ?", (book_id,))
        return WatchResult("series", book_id, row["author_id"] if row else None, book.title, series_id, series_title,
                           owned=bool(row) and row["ownership_status"] in ("owned", "owned_via_omnibus"))
    book_id = await upsert_standalone(conn, book, ctx)
    if book_id is None:
        raise LookupError("Audible lists no author for that book, so it can't be tracked.")
    await conn.execute("UPDATE books SET watched = 1 WHERE id = ?", (book_id,))
    row = await _one(conn, "SELECT author_id, ownership_status FROM books WHERE id = ?", (book_id,))
    assert row is not None
    return WatchResult("book", book_id, row["author_id"], book.title,
                       owned=row["ownership_status"] in ("owned", "owned_via_omnibus"))


async def _series_ignored(conn: aiosqlite.Connection, book: ProviderBook) -> bool:
    """Is the series Audible now puts this book in one the family chose to ignore? Then the nightly
    refresh leaves the book where it is rather than turning the series back on (a pasted link,
    being an explicit request, does turn it back on)."""
    ref = book.primary_series
    assert ref is not None
    row = await _one(
        conn,
        "SELECT 1 FROM series WHERE tracking_mode = 'ignored' AND (audible_series_asin = ? OR "
        "(normalized_title = ? AND author_id IN (SELECT id FROM authors WHERE normalized_name = ?)))",
        (ref.provider_series_id, normalize_text(ref.name), normalize_text(book.authors[0])),
    )
    return row is not None


@dataclass
class RefreshResult:
    checked: int = 0
    dates_changed: int = 0
    moved_to_series: int = 0
    new_series_ids: list[str] = field(default_factory=list)
    errors: list[str] = field(default_factory=list)


async def refresh_standalones(
    db_path: str | Path | None = None,
    settings: Settings | None = None,
    transport: httpx.AsyncBaseTransport | None = None,
    provider_kwargs: dict[str, Any] | None = None,
    today: date | None = None,
) -> RefreshResult:
    """Release dates and late series assignment for wanted books that are in no series."""
    cfg = settings or get_settings()
    target = db_path or cfg.db_path
    await init_db(target)
    result = RefreshResult()
    ctx = MatchContext(today=today or date.today())
    audible = AudibleProvider(regions=cfg.audible_regions_list, transport=transport, **(provider_kwargs or {}))
    try:
        async with open_db(target) as conn:
            cursor = await conn.execute(
                "SELECT asin FROM v_missing_books WHERE series_id IS NULL AND asin IS NOT NULL")
            asins = [r["asin"] for r in await cursor.fetchall()]
            await cursor.close()
            if not asins:
                return result
            try:
                products = await audible.get_products(asins)
            except Exception as exc:  # a provider outage must not fail the catalog job
                result.errors.append(str(exc))
                return result
            async with get_write_lock():
                for asin, book in products.items():
                    row = await _one(conn, "SELECT * FROM books WHERE asin = ? AND series_id IS NULL", (asin,))
                    if row is None:
                        continue
                    result.checked += 1
                    if book.primary_series is not None and book.primary_series.name and book.authors \
                            and not await _series_ignored(conn, book):
                        series_id, _, _ = await _place_in_series(conn, book, ctx)
                        result.moved_to_series += 1
                        result.new_series_ids.append(series_id)
                    elif await capture_release_date(conn, row, book.release_date, book.source_provider, ctx, None):
                        result.dates_changed += 1
                await conn.commit()
    finally:
        await audible.aclose()
    return result
