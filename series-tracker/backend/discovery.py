"""Watchlist seeding, the followed-narrator scan (Step B2) and "new Series #1" discovery (B.6).

* **Watchlist**: :func:`add_watch_author` / :func:`add_watch_series` create rows without ABS ids.
  The ABS sync re-links them by normalized name once something is acquired, and the catalog sync
  treats them like any other series.
* **Narrator scan** (weekly): Audible search by each followed narrator, newest first, 2 pages.
  Titles in a series we already track are merged into it (so they can become Missing); everything
  else is stored series-less, which keeps it out of Missing and in the "From Followed Narrators"
  panel. One ``narrator_new_release`` per narrator/title, suppressed on a narrator's first scan.
* **Followed authors**: for authors with ``watch_new_series = 1``, an Audible search sorted by
  release date finds book 1 of a series we do not know yet, and recent or upcoming books that are in
  no series at all (stored series-less, shown under "From followed authors", one
  ``new_announcement`` each). Dramatized and split editions never count as a new book or series.
  For a new series, the series is created (the next catalog
  sync fills in the rest) and ``new_series_launch`` is queued, suppressed for launches older than
  ``recent_days`` so turning the watch on does not alert on an author's whole back catalogue.
"""

from __future__ import annotations

import json
import logging
import re
import uuid
from collections import Counter
from dataclasses import dataclass, field, fields
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import aiosqlite
import httpx
from rapidfuzz import fuzz

from backend.config import Settings, get_settings
from backend.db import get_write_lock, init_db, open_db
from backend.edition_coverage import part_info
from backend.events import queue_event
from backend.matcher import (
    FUZZY_CROSS_SERIES,
    MatchContext,
    SeriesInfo,
    capture_release_date,
    classify_release,
    iso_date,
    link_narrators,
    strict_title_ratio,
    upsert_upstream_book,
)
from backend.normalize import author_key, normalize_text, parse_sequence
from backend.providers.audible import AudibleProvider
from backend.providers.editions import passes_guardrails
from backend.providers.models import ProviderBook

logger = logging.getLogger(__name__)

RECENT_LAUNCH_DAYS = 60
_ROLE_RE = re.compile(r"\s[-\u2013\u2014]\s")


def _now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S")


async def _one(conn: aiosqlite.Connection, sql: str, params: tuple[Any, ...]) -> aiosqlite.Row | None:
    cursor = await conn.execute(sql, params)
    row = await cursor.fetchone()
    await cursor.close()
    return row


async def _all(conn: aiosqlite.Connection, sql: str, params: tuple[Any, ...] = ()) -> list[aiosqlite.Row]:
    cursor = await conn.execute(sql, params)
    rows = await cursor.fetchall()
    await cursor.close()
    return list(rows)


def plain_series_name(title: str | None) -> str:
    """A series name without "The" in front or "Series" at the end. Unlike catalog_sync.series_key,
    "Saga" / "Trilogy" and what is in brackets count: an author can have a "Foo Saga" and a "Foo
    Trilogy"."""
    tokens = normalize_text(title).split()
    if len(tokens) > 1 and tokens[0] == "the":
        tokens = tokens[1:]
    if len(tokens) > 1 and tokens[-1] == "series":
        tokens = tokens[:-1]
    return " ".join(tokens)


# -- watchlist ----------------------------------------------------------------------------------


async def resolve_author(conn: aiosqlite.Connection, name: str, create: bool = True) -> str | None:
    """Find an author by normalized name or alias, else by the same name with other spaces or dots
    ("JRR Tolkien" / "J. R. R. Tolkien"); optionally create one."""
    norm = normalize_text(name)
    if not norm:
        return None
    row = await _one(conn, "SELECT id FROM authors WHERE normalized_name = ?", (norm,))
    if row is not None:
        return row["id"]
    for alias_row in await _all(conn, "SELECT id, aliases_json FROM authors WHERE aliases_json IS NOT NULL"):
        try:
            aliases = {normalize_text(str(a)) for a in json.loads(alias_row["aliases_json"])}
        except (ValueError, TypeError):
            continue
        if norm in aliases:
            return alias_row["id"]
    for other in await _all(conn, "SELECT id, name FROM authors a ORDER BY EXISTS "
                                  "(SELECT 1 FROM books b WHERE b.author_id = a.id) DESC, created_at"):
        if author_key(other["name"]) == author_key(name):
            return other["id"]
    if not create:
        return None
    new_id = str(uuid.uuid4())
    await conn.execute(
        "INSERT INTO authors (id, name, normalized_name) VALUES (?, ?, ?)", (new_id, name.strip(), norm)
    )
    return new_id


async def add_watch_author(conn: aiosqlite.Connection, name: str, watch_new_series: bool = True) -> str:
    author_id = await resolve_author(conn, name)
    assert author_id is not None, "author name must not be empty"
    await conn.execute(
        "UPDATE authors SET watch_new_series = ?, ignored = 0, updated_at = CURRENT_TIMESTAMP WHERE id = ?",
        (1 if watch_new_series else 0, author_id),
    )
    return author_id


# -- "did you mean" for a followed author ---------------------------------------------------------

NAME_SUGGEST = 75  # rapidfuzz ratio on squashed names: "Wil Wight" / "Will Wight"


@dataclass
class AuthorLookup:
    name: str | None  # the name to follow, in Audible's spelling, or None when unsure
    suggestions: list[str] = field(default_factory=list)


async def look_up_author(name: str, known: list[str], audible: AudibleProvider) -> AuthorLookup:
    """Check a typed author name against Audible. ``known``: author names already in the tracker,
    which are suggested as well. Two searches at most: Audible's author search finds nothing for a
    misspelled name, its keyword search usually does (checked live December 27, 2026)."""
    wanted = author_key(name)
    counts: Counter[str] = Counter()
    for query in ({"author": name}, {"keywords": name}):
        for book in await audible.search(**query):
            # "Christopher Tolkien - editor", "Ulrike Raimer-Nolte - translator"
            counts.update(a for a in book.authors if not _ROLE_RE.search(a))
        same = [n for n in counts if author_key(n) == wanted]
        if same:
            return AuthorLookup(max(same, key=lambda n: (normalize_text(n) == normalize_text(name), counts[n])))
    best: dict[str, tuple[float, int, str]] = {}
    for candidate in [*known, *counts]:
        score = fuzz.ratio(wanted, author_key(candidate))
        if score >= NAME_SUGGEST:
            rank = (score, counts[candidate], candidate)
            best[author_key(candidate)] = max(best.get(author_key(candidate), rank), rank)
    return AuthorLookup(None, [r[2] for r in sorted(best.values(), reverse=True)[:3]])


async def find_series(
    conn: aiosqlite.Connection, title: str, author_id: str | None, audible_series_asin: str | None = None
) -> aiosqlite.Row | None:
    """The series already in the tracker that this is: linked to the same Audible series (whatever
    it is called here), or the author's series with that name, an alias of it, or the name with only
    "The" or "Series" added, unless that one is linked to a different Audible series."""
    if audible_series_asin:
        row = await _one(
            conn, "SELECT * FROM series WHERE audible_series_asin = ? "
                  "ORDER BY tracking_mode = 'ignored', author_id IS NOT ?, created_at LIMIT 1",
            (audible_series_asin, author_id))
        if row is not None:
            return row
    norm = normalize_text(title)
    rows = await _all(conn, "SELECT * FROM series WHERE author_id = ? ORDER BY tracking_mode = 'ignored', created_at",
                      (author_id,))
    exact = next((r for r in rows if r["normalized_title"] == norm), None)
    if exact is not None:
        return exact
    for row in rows:
        if audible_series_asin and row["audible_series_asin"]:
            continue
        try:
            aliases = {normalize_text(str(a)) for a in json.loads(row["aliases_json"] or "[]")}
        except (ValueError, TypeError):
            aliases = set()
        if norm in aliases or plain_series_name(row["title"]) == plain_series_name(title):
            return row
    return None


async def add_watch_series(
    conn: aiosqlite.Connection,
    title: str,
    author_name: str,
    audible_series_asin: str | None = None,
    hardcover_series_id: int | None = None,
) -> str:
    author_id = await resolve_author(conn, author_name)
    assert author_id is not None, "author name must not be empty"
    norm = normalize_text(title)
    row = await find_series(conn, title, author_id, audible_series_asin)
    if row is not None:
        await conn.execute(
            """
            UPDATE series SET tracking_mode = CASE WHEN tracking_mode = 'ignored' THEN 'full_series' ELSE tracking_mode END,
                audible_series_asin = COALESCE(audible_series_asin, CASE WHEN mapping_locked = 0 THEN ? END),
                hardcover_series_id = COALESCE(hardcover_series_id, CASE WHEN mapping_locked = 0 THEN ? END),
                updated_at = CURRENT_TIMESTAMP
            WHERE id = ?
            """,
            (audible_series_asin, hardcover_series_id, row["id"]),
        )
        return row["id"]
    series_id = str(uuid.uuid4())
    await conn.execute(
        """
        INSERT INTO series (id, title, normalized_title, author_id, audible_series_asin, hardcover_series_id)
        VALUES (?, ?, ?, ?, ?, ?)
        """,
        (series_id, title.strip(), norm, author_id, audible_series_asin, hardcover_series_id),
    )
    return series_id


# -- narrator scan ------------------------------------------------------------------------------


@dataclass
class ScanResult:
    narrators_scanned: int = 0
    books_seen: int = 0
    linked_to_series: int = 0
    stored_standalone: int = 0
    events_queued: int = 0
    errors: list[str] = field(default_factory=list)


async def _series_for(conn: aiosqlite.Connection, book: ProviderBook) -> aiosqlite.Row | None:
    for ref in book.series:
        if ref.provider_series_id:
            row = await _one(
                conn, "SELECT * FROM series WHERE audible_series_asin = ? AND tracking_mode <> 'ignored'",
                (ref.provider_series_id,),
            )
            if row is not None:
                return row
    return None


async def upsert_standalone(conn: aiosqlite.Connection, book: ProviderBook, ctx: MatchContext) -> str | None:
    """Store a title outside any tracked series (series_id NULL), deduped by ASIN then author+title."""
    if book.asin:
        row = await _one(conn, "SELECT id FROM books WHERE asin = ?", (book.asin,))
        if row is not None:
            await link_narrators(conn, row["id"], book.narrators)
            return row["id"]
    if not book.authors:
        return None
    author_id = await resolve_author(conn, book.authors[0])
    norm_title = normalize_text(book.title) or "untitled"
    row = await _one(
        conn, "SELECT id FROM books WHERE series_id IS NULL AND author_id = ? AND normalized_title = ?",
        (author_id, norm_title),
    )
    if row is not None:
        await link_narrators(conn, row["id"], book.narrators)
        return row["id"]
    book_id = str(uuid.uuid4())
    ref = book.primary_series
    seq_num, _, _, _ = parse_sequence(ref.sequence if ref else None)
    await conn.execute(
        """
        INSERT INTO books (id, series_id, author_id, title, normalized_title, sequence, sequence_num, asin,
                           publisher, edition_type, source_provider, release_status, ownership_status, description)
        VALUES (?, NULL, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'missing', ?)
        """,
        (book_id, author_id, book.title, norm_title, ref.sequence if ref else None, seq_num, book.asin,
         book.publisher, book.edition_type, book.source_provider, classify_release(None, ctx.today), book.description),
    )
    inserted = await _one(conn, "SELECT * FROM books WHERE id = ?", (book_id,))
    await capture_release_date(conn, inserted, book.release_date, book.source_provider, ctx, None, emit_events=False)
    await link_narrators(conn, book_id, book.narrators)
    return book_id


async def scan_followed_narrators(
    db_path: str | Path | None = None,
    settings: Settings | None = None,
    transport: httpx.AsyncBaseTransport | None = None,
    provider_kwargs: dict[str, Any] | None = None,
    today: date | None = None,
) -> ScanResult:
    cfg = settings or get_settings()
    target = db_path or cfg.db_path
    await init_db(target)
    result = ScanResult()
    ctx = MatchContext(today=today or date.today())
    audible = AudibleProvider(regions=cfg.audible_regions_list, transport=transport, **(provider_kwargs or {}))
    try:
        async with open_db(target) as conn:
            narrators = await _all(conn, "SELECT * FROM narrators WHERE followed = 1")
            for narrator in narrators:
                try:
                    books = await audible.search_by_narrator(narrator["name"])
                except Exception as exc:  # one narrator's failure must not stop the scan
                    result.errors.append(f"{narrator['name']}: {exc}")
                    continue
                result.narrators_scanned += 1
                watermark = (narrator["last_scanned_at"] or "")[:10] or None
                first_scan = watermark is None
                async with get_write_lock():
                    try:
                        for book in books:
                            if not passes_guardrails(book, cfg.allowed_languages_list) or not book.asin:
                                continue
                            released = iso_date(book.release_date)
                            if watermark and released and released <= watermark:
                                continue  # only titles released or announced after the last scan
                            result.books_seen += 1
                            series_row = await _series_for(conn, book)
                            if series_row is not None:
                                info = SeriesInfo(series_row["id"], series_row["title"], series_row["author_id"],
                                                  series_row["tracking_mode"], series_row["edition_preference"],
                                                  series_row["last_synced_at"] is None)
                                ref = next((r for r in book.series if r.provider_series_id == series_row["audible_series_asin"]), None)
                                book_id = (await upsert_upstream_book(conn, info, book, ref.sequence if ref else None, ctx)).book_id
                                result.linked_to_series += 1
                            else:
                                book_id = await upsert_standalone(conn, book, ctx)
                                result.stored_standalone += 1
                            if book_id is None:
                                continue
                            owned = await _one(conn, "SELECT 1 FROM books WHERE id = ? AND ownership_status IN "
                                                     "('owned', 'owned_via_omnibus', 'pending_ingest')", (book_id,))
                            if owned is not None:
                                continue  # already on the shelf: not news
                            if await queue_event(
                                conn,
                                "narrator_new_release",
                                {"narrator": narrator["name"], "title": book.title, "asin": book.asin,
                                 "release_date": released, "authors": book.authors},
                                suppressed=first_scan,
                                book_id=book_id,
                                narrator_id=narrator["id"],
                                asin=book.asin,
                            ):
                                result.events_queued += 0 if first_scan else 1
                        await conn.execute(
                            "UPDATE narrators SET last_scanned_at = ? WHERE id = ?", (_now(), narrator["id"])
                        )
                        await conn.commit()
                    except Exception as exc:  # one narrator's bad data must not stop the scan
                        if conn.in_transaction:
                            await conn.rollback()
                        result.errors.append(f"{narrator['name']}: {exc}")
    finally:
        await audible.aclose()
    return result


# -- new Series #1 discovery --------------------------------------------------------------------


@dataclass
class DiscoveryResult:
    authors_checked: int = 0
    series_created: int = 0
    standalone_added: int = 0
    alerts: int = 0
    new_series_ids: list[str] = field(default_factory=list)
    errors: list[str] = field(default_factory=list)

    def add(self, other: DiscoveryResult) -> None:
        for f in fields(self):
            setattr(self, f.name, getattr(self, f.name) + getattr(other, f.name))


async def _author_standalone(
    conn: aiosqlite.Connection, book: ProviderBook, author: aiosqlite.Row, ctx: MatchContext,
    result: DiscoveryResult,
) -> None:
    """A recent or upcoming book by a followed author that Audible has not put in a series (yet).

    It is stored series-less, so it stays out of Missing and shows under "From followed authors".
    Once Audible gives it a series, the series is found like any other (book 1 here, or the
    catalog sync of a tracked series) and the row moves into it by its ASIN."""
    if not book.asin:
        return
    existed = await _one(conn, "SELECT 1 FROM books WHERE asin = ?", (book.asin,))
    if existed is None:
        # Already on the shelf under another title form or filed in a series of the family's own
        # (ABS rows often have no ASIN): not a new book.
        owned = await _all(
            conn, "SELECT title FROM books WHERE author_id = ? AND edition_type = 'standard' "
                  "AND ownership_status IN ('owned', 'owned_via_omnibus', 'pending_ingest')", (author["id"],))
        if any(strict_title_ratio(book.title, r["title"]) >= FUZZY_CROSS_SERIES for r in owned):
            return
    book_id = await upsert_standalone(conn, book, ctx)
    if book_id is None:
        return
    if existed is None:
        result.standalone_added += 1
    row = await _one(conn, "SELECT * FROM books WHERE id = ?", (book_id,))
    if row is None or row["ownership_status"] != "missing" or row["series_id"] is not None:
        return  # owned already, or a book of a series the catalog sync looks after
    if await queue_event(
        conn,
        "new_announcement",
        {"book_id": book_id, "title": book.title, "author": author["name"], "series": None,
         "release_date": iso_date(book.release_date)},
        suppressed=False,
        book_id=book_id,
    ):
        result.alerts += 1


async def _discover_for_author(
    conn: aiosqlite.Connection, author: aiosqlite.Row, hits: list[ProviderBook], cfg: Settings,
    ctx: MatchContext, cutoff: str, result: DiscoveryResult,
) -> None:
    """Store one followed author's new series and series-less books. The caller holds the write lock
    and commits."""
    known = await _all(
        conn, "SELECT normalized_title, audible_series_asin FROM series WHERE author_id = ?", (author["id"],)
    )
    known_asins = {r["audible_series_asin"] for r in known if r["audible_series_asin"]}
    known_titles = {r["normalized_title"] for r in known}
    wanted_author = author_key(author["name"])
    for book in hits:
        if not any(author_key(a) == wanted_author for a in book.authors):
            continue
        if not passes_guardrails(book, cfg.allowed_languages_list):
            continue
        if book.edition_type != "standard" or part_info(book.title) != (None, None):
            # A dramatized or split release ("Year One (2 of 3) [Dramatized
            # Adaptation]") is an edition of a book, not a new book or series.
            continue
        released = iso_date(book.release_date)
        recent = released is None or released >= cutoff
        ref = next((r for r in book.series if parse_sequence(r.sequence)[0] == 1.0
                    and not parse_sequence(r.sequence)[1]), None)
        if ref is None or not ref.name:
            if not book.series and recent:
                await _author_standalone(conn, book, author, ctx, result)
            continue
        if ref.provider_series_id in known_asins or normalize_text(ref.name) in known_titles:
            continue
        if await find_series(conn, ref.name, author["id"], ref.provider_series_id) is not None:
            continue  # in the tracker under a slightly different name
        series_id = await add_watch_series(conn, ref.name, author["name"], ref.provider_series_id)
        known_asins.add(ref.provider_series_id)
        known_titles.add(normalize_text(ref.name))
        # A book announced earlier without a series (and alerted then) that has now
        # been given one moves into it; its series launch is not news again.
        announced = book.asin is not None and await _one(
            conn,
            "SELECT 1 FROM books b JOIN notifications_log n ON n.book_id = b.id "
            "AND n.event_type = 'new_announcement' AND n.delivery_status <> 'suppressed' "
            "WHERE b.asin = ? AND b.series_id IS NULL",
            (book.asin,),
        ) is not None
        info = SeriesInfo(series_id, ref.name, author["id"], "full_series", "standard", True)
        upserted = await upsert_upstream_book(conn, info, book, ref.sequence, ctx)
        result.series_created += 1
        result.new_series_ids.append(series_id)
        alert = recent and not announced
        if await queue_event(
            conn,
            "new_series_launch",
            {"series": ref.name, "author": author["name"], "book_id": upserted.book_id,
             "title": book.title, "release_date": released},
            suppressed=not alert,
            book_id=upserted.book_id,
            series_id=series_id,
        ) and alert:
            result.alerts += 1


async def discover_new_series(
    db_path: str | Path | None = None,
    settings: Settings | None = None,
    transport: httpx.AsyncBaseTransport | None = None,
    provider_kwargs: dict[str, Any] | None = None,
    today: date | None = None,
    recent_days: int = RECENT_LAUNCH_DAYS,
) -> DiscoveryResult:
    cfg = settings or get_settings()
    target = db_path or cfg.db_path
    await init_db(target)
    result = DiscoveryResult()
    ctx = MatchContext(today=today or date.today())
    cutoff = (ctx.today - timedelta(days=recent_days)).isoformat()
    audible = AudibleProvider(regions=cfg.audible_regions_list, transport=transport, **(provider_kwargs or {}))
    try:
        async with open_db(target) as conn:
            authors = await _all(conn, "SELECT * FROM authors WHERE watch_new_series = 1 AND ignored = 0")
            for author in authors:
                found = DiscoveryResult(authors_checked=1)
                try:
                    hits = await audible.search(author=author["name"], sort_by="-ReleaseDate", max_pages=1)
                    async with get_write_lock():
                        try:
                            await _discover_for_author(conn, author, hits, cfg, ctx, cutoff, found)
                            await conn.commit()
                        except Exception:
                            await conn.rollback()
                            raise
                except Exception as exc:  # one author's bad data must not stop the check
                    logger.warning("new-series check failed for %s: %s", author["name"], exc, exc_info=True)
                    result.errors.append(f"{author['name']}: {exc}")
                    continue
                result.add(found)
    finally:
        await audible.aclose()
    return result
