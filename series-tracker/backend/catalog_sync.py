"""Step B: upstream catalog waterfall (every 24h) feeding the Step C matcher.

For each due series (not ignored, ``next_sync_after`` passed):

1. **Audible** (provider_mode auto/audible/both/all): resolve the series ASIN, stored or
   discovered from an owned book's relationships (title/author search when it has no ASIN), then
   pull the ordered children.
2. **Hardcover** when Audible found nothing (auto) or provider_mode is hardcover/both/all.
   Released books with no audiobook edition are skipped; announcements are kept.
3. **Apple Books** (apple/all) and the **ABS community providers** (community/all, or any series
   whose edition preference includes dramatized editions).
4. Language / abridged guardrails, then :func:`backend.matcher.upsert_upstream_book` per title,
   omnibus expansion, narrator continuity and release-status refresh, committed per series.
5. Optional (off by default, shelved 2026-12-19): price / Plus capture for the series' Wanted and
   Upcoming Audible titles.

A provider failure backs that series off exponentially (``consecutive_failures``) without stopping
the run. When the database held no upstream books at the start, every event is suppressed and one
summary digest is queued instead (first-sync suppression).
"""

from __future__ import annotations

import argparse
import asyncio
import logging
import re
import sys
import time
import uuid
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import aiosqlite
import httpx
from rapidfuzz import fuzz

from backend.config import Settings, get_settings
from backend.covers import download_covers, record_cover_paths
from backend.db import get_write_lock, init_db, open_db
from backend.events import queue_event
from backend.edition_coverage import refresh_edition_coverage
from backend.matcher import (
    FUZZY_CROSS_SERIES,
    FUZZY_OWNED,
    MatchContext,
    SeriesInfo,
    apply_omnibus_ownership,
    boxes_are_volumes,
    mark_title_box_sets,
    check_narrator_continuity,
    detach_moved_asins,
    drop_placeholder_rows,
    fold_regional_rows,
    is_tba,
    loose_title_ratio,
    rebuild_search_index,
    reconcile_owned_duplicates,
    release_uncovered_volumes,
    series_entries,
    settle_reviews,
    strict_title_ratio,
    unmark_title_box_sets,
    refresh_owned_editions,
    refresh_release_status,
    title_box_range,
    title_ratio,
    upsert_upstream_book,
)
from backend.normalize import normalize_text, parse_sequence
from backend.providers import build_providers
from backend.providers.abs_community import ABSCommunityProvider
from backend.providers.apple_books import AppleBooksProvider
from backend.providers.audible import REGION_COUNTRY, AudibleProvider
from backend.providers.base import ProviderError
from backend.providers.editions import is_placeholder, passes_guardrails
from backend.providers.hardcover import HardcoverProvider
from backend.providers.models import ProviderBook, ProviderSeries

logger = logging.getLogger(__name__)

RESYNC_HOURS = 20
MAX_BACKOFF_HOURS = 24 * 7
SERIES_NAME_MATCH = 92  # rapidfuzz plain ratio on series_key()


@dataclass
class CatalogSyncResult:
    run_id: str
    status: str
    duration_seconds: float
    series_processed: int = 0
    series_failed: int = 0
    new_missing: int = 0
    new_upcoming: int = 0
    covers_cached: int = 0
    counts: dict[str, int] = field(default_factory=dict)
    errors: list[str] = field(default_factory=list)


def _utc_now() -> datetime:
    return datetime.now(timezone.utc)


def _fmt(ts: datetime) -> str:
    return ts.strftime("%Y-%m-%d %H:%M:%S")


_SERIES_NOISE = {"series", "saga", "trilogy", "duology", "quartet"}
_PAREN = re.compile(r"[\(\[][^\)\]]*[\)\]]")


def series_key(name: str | None) -> str:
    """Series name for comparison: no brackets, leading article or 'series'/'saga'-type suffixes."""
    tokens = normalize_text(_PAREN.sub(" ", name or "")).split()
    if tokens and tokens[0] in ("the", "a", "an"):
        tokens = tokens[1:]
    while tokens and tokens[-1] in _SERIES_NOISE:
        tokens = tokens[:-1]
    return " ".join(tokens)


def series_name_matches(a: str | None, b: str | None) -> bool:
    """Same series name, allowing only small spelling differences.

    Deliberately not a token-set/partial match: "Carl" must not match "Dungeon Crawler Carl", and
    "The Expanse" must not match "The Expanse Novellas".
    """
    ka, kb = series_key(a), series_key(b)
    if not ka or not kb:
        return False
    return ka == kb or fuzz.ratio(ka, kb) >= SERIES_NAME_MATCH


def _sequence_for(book: ProviderBook, ps: ProviderSeries, series_title: str) -> str | None:
    for ref in book.series:
        if ps.provider_series_id and ref.provider_series_id == ps.provider_series_id:
            return ref.sequence
    for ref in book.series:
        if series_name_matches(ref.name, series_title) or series_name_matches(ref.name, ps.name):
            return ref.sequence
    return book.series[0].sequence if book.series else None


async def _rows(conn: aiosqlite.Connection, sql: str, params: tuple[Any, ...] = ()) -> list[aiosqlite.Row]:
    cursor = await conn.execute(sql, params)
    rows = await cursor.fetchall()
    await cursor.close()
    return list(rows)


# -- provider steps -----------------------------------------------------------------------------


async def discover_audible_series_asin(
    conn: aiosqlite.Connection, series_row: aiosqlite.Row, author_name: str, audible: AudibleProvider
) -> str | None:
    """Find the Audible series ASIN from the series' own books (by ASIN, else by title search)."""
    title = series_row["title"]
    books = await _rows(
        conn,
        "SELECT b.title, b.asin FROM books b JOIN book_series bs ON bs.book_id = b.id AND bs.series_id = ? "
        "ORDER BY bs.is_primary DESC, bs.sequence_num LIMIT 5",
        (series_row["id"],),
    )
    asins = [b["asin"] for b in books if b["asin"]]
    candidates: list[ProviderBook] = []
    if asins:
        candidates = list((await audible.get_products(asins)).values())
    elif books:
        hits = await audible.search(title=books[0]["title"], author=author_name, page_size=10)
        wanted_author = normalize_text(author_name)
        candidates = [
            h for h in hits
            if title_ratio(h.title, books[0]["title"]) >= 0.88
            and any(normalize_text(a) == wanted_author for a in h.authors)
        ]
    picked = _pick_series_ref([ref for book in candidates for ref in book.series], title)
    if picked:
        return picked
    # Last resort (e.g. only an omnibus is owned): search by series name + author and accept a
    # series relationship whose name matches.
    wanted_author = normalize_text(author_name)
    refs = []
    for hit in await audible.search(keywords=title, author=author_name, page_size=20):
        if any(normalize_text(a) == wanted_author for a in hit.authors):
            refs.extend(hit.series)
    return _pick_series_ref(refs, title)


def _pick_series_ref(refs: list[Any], title: str) -> str | None:
    """Choose among matching series deterministically. Audible often lists one book in several
    orderings ("Riftwar Cycle [Publication Order]" and "[Chronological Order]"), which
    series_name_matches treats as the same name: prefer an exact name, then publication order,
    then any bracket-free name, then the lowest ASIN."""
    def rank(ref: Any) -> tuple[int, str]:
        name = normalize_text(ref.name)
        if name == normalize_text(title):
            return (0, ref.provider_series_id)
        if "publication order" in name:
            return (1, ref.provider_series_id)
        if not _PAREN.search(ref.name or ""):
            return (2, ref.provider_series_id)
        return (3, ref.provider_series_id)

    matching = [r for r in refs if r.provider_series_id and series_name_matches(r.name, title)]
    return min(matching, key=rank).provider_series_id if matching else None


def _hardcover_keep(book: ProviderBook, today: date) -> bool:
    """Keep audiobook editions, plus not-yet-released announcements (audio often comes later)."""
    if book.provider_ids.get("has_audio_edition"):
        return True
    return book.release_date is None or book.release_date > today.isoformat()


def _sold_at_home(book: ProviderBook, home: str) -> bool | None:
    """Is this listing for sale in the home region? None when Audible doesn't say."""
    if book.sale_countries:
        return REGION_COUNTRY[home] in book.sale_countries
    return None if book.region in (None, home) else False


def link_regional_titles(
    fetched: list[tuple[ProviderBook, str | None]], home: str
) -> list[tuple[ProviderBook, str | None]]:
    """Treat a listing sold only outside the home region as another title of the home listing at
    the same number ("Red Star Rising" in the UK, "Dragonseye" in the US) and keep the home one,
    with the other's ASIN on it (Justin, December 23, 2026: US titles by default). A book sold only
    abroad has no home listing at its number, so it stays.

    A foreign edition whose title is that of the home listing at *another* number was numbered wrongly
    upstream ("Written in My Own Heart's Blood (International Edition)" is 8.5 in Outlander, the
    number of a novella): it goes with the title, not the number."""
    def slot(book: ProviderBook, seq: str | None) -> tuple[float, str] | None:
        num, omnibus, _, _ = parse_sequence(seq)
        if book.source_provider != "audible" or num is None or omnibus or title_box_range(book.title, num):
            return None
        return num, book.edition_type

    at_home: dict[tuple[float, str], list[ProviderBook]] = {}
    for book, seq in fetched:
        key = slot(book, seq)
        if key and _sold_at_home(book, home) and not is_tba(book.release_date):
            at_home.setdefault(key, []).append(book)
    kept = []
    for book, seq in fetched:
        key = slot(book, seq)
        here = at_home.get(key, []) if key and book.asin and _sold_at_home(book, home) is False else []
        options = here
        if any(loose_title_ratio(here[0].title, o.title) < FUZZY_OWNED for o in here[1:]):
            # Different home books share the number: only a matching title says which one it is.
            options = [o for o in options if loose_title_ratio(book.title, o.title) >= FUZZY_OWNED][:1]
        if here and not any(loose_title_ratio(book.title, o.title) >= FUZZY_OWNED for o in here):
            namesakes = [(num, o) for (num, edition), group in at_home.items() if (num, edition) != key
                         and edition == key[1] for o in group
                         if strict_title_ratio(book.title, o.title) >= FUZZY_CROSS_SERIES]
            if len({num for num, _ in namesakes}) == 1:
                options = [namesakes[0][1]]
        if options:
            options[0].regional_asins.append(book.asin)
        else:
            kept.append((book, seq))
    return kept


async def fetch_series_books(
    conn: aiosqlite.Connection,
    series_row: aiosqlite.Row,
    author_name: str,
    providers: dict[str, Any],
    cfg: Settings,
    today: date,
) -> tuple[list[tuple[ProviderBook, str | None]], dict[str, Any], list[ProviderBook]]:
    """Run the provider waterfall for one series. Returns ([(book, sequence)], series id updates,
    placeholder listings that were left out)."""
    mode = series_row["provider_mode"]
    title = series_row["title"]
    fetched: list[tuple[ProviderBook, str | None]] = []
    id_updates: dict[str, Any] = {}

    audible: AudibleProvider = providers["audible"]
    audible_found = False
    if mode in ("auto", "audible", "both", "all"):
        asin = series_row["audible_series_asin"] or await discover_audible_series_asin(
            conn, series_row, author_name, audible
        )
        if asin:
            ps = await audible.get_series(asin)
            if ps is not None and ps.books:
                audible_found = True
                fetched.extend((b, _sequence_for(b, ps, title)) for b in ps.books)
                if not series_row["audible_series_asin"]:
                    id_updates["audible_series_asin"] = asin

    hardcover: HardcoverProvider = providers["hardcover"]
    want_hardcover = mode in ("hardcover", "both", "all") or (mode == "auto" and not audible_found)
    if want_hardcover and hardcover.authorization:
        ps = await hardcover.resolve_series(title, author_name, series_row["hardcover_series_id"])
        if ps is not None:
            if not series_row["hardcover_series_id"] and ps.provider_series_id:
                id_updates["hardcover_series_id"] = int(ps.provider_series_id)
            fetched.extend((b, _sequence_for(b, ps, title)) for b in ps.books if _hardcover_keep(b, today))

    if mode in ("apple", "all"):
        apple: AppleBooksProvider = providers["apple_books"]
        for book in await apple.search_author(author_name):
            ref = book.primary_series
            if ref and series_name_matches(ref.name, title):
                fetched.append((book, ref.sequence))
                cid = book.provider_ids.get("apple_collection_id")
                if cid and not series_row["apple_collection_id"]:
                    id_updates.setdefault("apple_collection_id", cid)

    if mode in ("community", "all") or series_row["edition_preference"] in ("dramatized", "both"):
        community: ABSCommunityProvider = providers["abs_community"]
        for source_books in (await community.search(title, author_name)).values():
            for book in source_books:
                ref = book.primary_series
                if ref and series_name_matches(ref.name, title):
                    fetched.append((book, ref.sequence))

    allowed = cfg.allowed_languages_list
    kept = [(b, seq) for b, seq in fetched if passes_guardrails(b, allowed) and not is_non_book(b)]
    # A numbered series' released unnumbered entries are companions and collections ("Memory's
    # Legion", "Arcanum Unbounded" under Mistborn), not volumes the family is missing. Unreleased
    # ones stay: Audible often lists a new announcement before it gives it a number.
    if any(parse_sequence(seq)[0] is not None for _, seq in kept):
        cutoff = today.isoformat()
        kept = [
            (b, seq) for b, seq in kept
            if parse_sequence(seq)[0] is not None or (b.release_date and str(b.release_date)[:10] > cutoff)
        ]
    placeholders = [b for b, _ in fetched if is_placeholder(b) and b.asin]
    return link_regional_titles(kept, audible.regions[0]), id_updates, placeholders


_NON_BOOK_RE = re.compile(
    r"\b(role ?playing game|sourcebook|core ?rule ?book|game master s guide|colou?ring book)\b"
)


def is_non_book(book: ProviderBook) -> bool:
    """Tie-in products that series listings carry alongside the books."""
    return bool(_NON_BOOK_RE.search(normalize_text(f"{book.title} {book.subtitle or ''}")))


async def capture_deals(conn: aiosqlite.Connection, series_id: str, audible: AudibleProvider) -> int:
    """Price / Plus for the series' Wanted and Upcoming Audible titles (owned ones are skipped)."""
    rows = await _rows(
        conn,
        """
        SELECT asin FROM books
        WHERE series_id = ? AND asin IS NOT NULL AND ownership_status = 'missing'
          AND source_provider = 'audible'
          AND (price_checked_at IS NULL OR price_checked_at < datetime('now', '-20 hours'))
        """,
        (series_id,),
    )
    if not rows:
        return 0
    deals = await audible.get_products([r["asin"] for r in rows], include_deals=True)
    async with get_write_lock():
        for asin, book in deals.items():
            await conn.execute(
                """
                UPDATE books SET audible_plus = ?, price_list = ?, price_sale = ?, price_currency = ?,
                                 price_checked_at = CURRENT_TIMESTAMP
                WHERE asin = ?
                """,
                (
                    None if book.audible_plus is None else int(book.audible_plus),
                    book.price_list, book.price_sale, book.price_currency, asin,
                ),
            )
        await conn.commit()
    return len(deals)


# -- per-series ---------------------------------------------------------------------------------


async def sync_one_series(
    conn: aiosqlite.Connection,
    series_row: aiosqlite.Row,
    providers: dict[str, Any],
    cfg: Settings,
    ctx: MatchContext,
    pending_covers: dict[str, str],
    with_deals: bool = False,
) -> None:
    author_name = series_row["author_name"]
    fetched, id_updates, placeholders = await fetch_series_books(conn, series_row, author_name, providers, cfg, ctx.today)

    info = SeriesInfo(
        id=series_row["id"],
        title=series_row["title"],
        author_id=series_row["author_id"],
        tracking_mode=series_row["tracking_mode"],
        edition_preference=series_row["edition_preference"],
        first_sync=series_row["last_synced_at"] is None,
    )
    ctx.listing_asins = {b.asin: parse_sequence(seq)[0] for b, seq in fetched if b.asin}
    # Entries whose ASIN is already known go first, so a second edition at the same number finds
    # the owned copy already placed in this series instead of being inserted as missing.
    known = {
        r["asin"] for r in await _rows(
            conn,
            f"SELECT asin FROM books WHERE asin IN ({','.join('?' for _ in ctx.listing_asins)})",
            tuple(ctx.listing_asins),
        )
    } if ctx.listing_asins else set()
    fetched = sorted(fetched, key=lambda item: 0 if item[0].asin in known else 1)
    async with get_write_lock():
        ctx.bump("placeholders_dropped", await drop_placeholder_rows(conn, placeholders, [b for b, _ in fetched]))
        for book, _seq in fetched:
            await detach_moved_asins(conn, ctx.listing_asins, book)
            ctx.bump("regional_folded", await fold_regional_rows(conn, book))
        ctx.box_volumes = boxes_are_volumes(
            [(b.title, seq) for b, seq in fetched] + await series_entries(conn, info.id))
        if ctx.box_volumes:
            await unmark_title_box_sets(conn, info.id)
        else:
            ctx.bump("box_sets_marked", await mark_title_box_sets(conn, info.id))
        ctx.bump("duplicates_folded", await reconcile_owned_duplicates(conn, info, ctx.listing_asins))
        # Before asking anything again: volumes inside an owned box set are owned.
        ctx.bump("owned_via_omnibus", await apply_omnibus_ownership(conn, info.id))
        ctx.bump("reviews_settled", await settle_reviews(conn, info))
        for book, seq in fetched:
            result = await upsert_upstream_book(conn, info, book, seq, ctx)
            if book.cover_url and result.action != "merged":
                pending_covers.setdefault(result.book_id, book.cover_url)
        if id_updates and not series_row["mapping_locked"]:
            cols = ", ".join(f"{k} = ?" for k in id_updates)
            await conn.execute(f"UPDATE series SET {cols} WHERE id = ?", (*id_updates.values(), info.id))
        # After the listing has said what the box sets hold.
        ctx.bump("box_volumes_released", await release_uncovered_volumes(conn, info.id))
        ctx.bump("owned_via_omnibus", await apply_omnibus_ownership(conn, info.id))
        ctx.bump("narrator_mismatch", await check_narrator_continuity(conn, info, ctx))
        await refresh_release_status(conn, ctx.today, info.id)
        now = _utc_now()
        await conn.execute(
            """
            UPDATE series SET last_synced_at = ?, consecutive_failures = 0, next_sync_after = ?,
                              updated_at = CURRENT_TIMESTAMP
            WHERE id = ?
            """,
            (_fmt(now), _fmt(now + timedelta(hours=RESYNC_HOURS)), info.id),
        )
        await conn.commit()

    if with_deals and series_row["provider_mode"] in ("auto", "audible", "both", "all"):
        try:
            ctx.bump("deals_checked", await capture_deals(conn, info.id, providers["audible"]))
        except ProviderError as exc:  # prices are informational; never fail the series for them
            ctx.bump("deal_errors")
            logger.info("deal capture failed for %s: %s", info.title, exc)


async def _record_failure(conn: aiosqlite.Connection, series_row: aiosqlite.Row) -> None:
    failures = int(series_row["consecutive_failures"] or 0) + 1
    hours = min(2**failures, MAX_BACKOFF_HOURS)
    async with get_write_lock():
        await conn.execute(
            "UPDATE series SET consecutive_failures = ?, next_sync_after = ? WHERE id = ?",
            (failures, _fmt(_utc_now() + timedelta(hours=hours)), series_row["id"]),
        )
        await conn.commit()


# -- run ----------------------------------------------------------------------------------------


async def sync_catalog(
    db_path: str | Path | None = None,
    settings: Settings | None = None,
    transport: httpx.AsyncBaseTransport | None = None,
    series_ids: list[str] | None = None,
    limit: int | None = None,
    provider_kwargs: dict[str, Any] | None = None,
    today: date | None = None,
    fetch_covers: bool = True,
    with_deals: bool = False,  # price / Plus capture is shelved for now (2026-12-19)
) -> CatalogSyncResult:
    cfg = settings or get_settings()
    target = db_path or cfg.db_path
    await init_db(target)
    started = time.perf_counter()
    run_id = str(uuid.uuid4())
    started_at = _fmt(_utc_now())
    errors: list[str] = []

    async with open_db(target) as conn:
        async with get_write_lock():
            await conn.execute(
                "INSERT INTO sync_runs (id, job_type, started_at, status) VALUES (?, 'catalog_sync', ?, 'running')",
                (run_id, started_at),
            )
            existing = await _rows(conn, "SELECT 1 FROM books WHERE source_provider <> 'abs' LIMIT 1")
            ctx = MatchContext(today=today or date.today(), suppress_all=not existing)
            ctx.bump("owned_editions_updated", await refresh_owned_editions(conn))
            await conn.commit()

        if series_ids:
            marks = ",".join("?" for _ in series_ids)
            where, params = f"s.id IN ({marks})", tuple(series_ids)
        else:
            where = ("s.tracking_mode <> 'ignored' AND a.ignored = 0 "
                     "AND (s.next_sync_after IS NULL OR s.next_sync_after <= ?)")
            params = (started_at,)
        series_rows = await _rows(
            conn,
            f"""
            SELECT s.*, a.name AS author_name FROM series s JOIN authors a ON a.id = s.author_id
            WHERE {where}
            ORDER BY s.last_synced_at IS NOT NULL, s.last_synced_at
            {"LIMIT " + str(int(limit)) if limit else ""}
            """,
            params,
        )

        providers = build_providers(cfg, transport=transport, **(provider_kwargs or {}))
        providers["abs_community"].start_pass()
        pending_covers: dict[str, str] = {}
        processed = failed = 0
        try:
            for row in series_rows:
                try:
                    await sync_one_series(conn, row, providers, cfg, ctx, pending_covers, with_deals)
                    processed += 1
                except Exception as exc:  # one bad series must not stop the pass
                    failed += 1
                    errors.append(f"{row['title']}: {exc}")
                    if isinstance(exc, ProviderError):
                        logger.warning("catalog sync failed for %s: %s", row["title"], exc)
                    else:
                        logger.exception("catalog sync crashed for %s", row["title"])
                    if conn.in_transaction:
                        await conn.rollback()
                    await _record_failure(conn, row)
        finally:
            for provider in providers.values():
                await provider.aclose()

        async with get_write_lock():
            await refresh_release_status(conn, ctx.today)
            ctx.bump("edition_coverage_changed", await refresh_edition_coverage(conn))
            ctx.bump("search_rows", await rebuild_search_index(conn))
            counts = {
                r["release_status"]: int(r["n"])
                for r in await _rows(
                    conn,
                    """
                    SELECT release_status, count(*) AS n FROM v_missing_books
                    WHERE first_seen_at >= ? GROUP BY release_status
                    """,
                    (started_at,),
                )
            }
            new_missing = counts.get("released", 0)
            new_upcoming = counts.get("upcoming", 0) + counts.get("tba", 0)
            if ctx.suppress_all and ctx.counts.get("inserted"):
                await queue_event(
                    conn,
                    "digest",
                    {"kind": "first_sync", "series": processed, "new_missing": new_missing,
                     "new_upcoming": new_upcoming, "inserted": ctx.counts.get("inserted", 0)},
                    period_start=f"first-sync-{ctx.today.isoformat()}",
                )
            status = "success" if not failed or processed else "failed"
            await conn.execute(
                """
                UPDATE sync_runs SET finished_at = ?, status = ?, items_processed = ?,
                       new_missing_count = ?, new_upcoming_count = ?, error_summary = ?
                WHERE id = ?
                """,
                (_fmt(_utc_now()), status, processed, new_missing, new_upcoming,
                 "; ".join(errors)[:2000] or None, run_id),
            )
            await conn.commit()

        covers = 0
        if fetch_covers and pending_covers:
            # Downloads run without the write lock; only the path updates take it.
            paths = await download_covers(conn, pending_covers, cfg.covers_dir, transport)
            if paths:
                async with get_write_lock():
                    covers = await record_cover_paths(conn, paths)
                    await conn.commit()

    return CatalogSyncResult(
        run_id=run_id,
        status=status,
        duration_seconds=round(time.perf_counter() - started, 2),
        series_processed=processed,
        series_failed=failed,
        new_missing=new_missing,
        new_upcoming=new_upcoming,
        covers_cached=covers,
        counts=dict(ctx.counts),
        errors=errors,
    )


def main() -> int:
    parser = argparse.ArgumentParser(description="Run the upstream catalog sync (PLAN_V3 Step B/C)")
    parser.add_argument("--limit", type=int, help="Only sync this many due series")
    parser.add_argument("--series-id", action="append", help="Sync these series ids (repeatable), due or not")
    parser.add_argument("--no-covers", action="store_true")
    parser.add_argument("--deals", action="store_true", help="Also capture Audible price / Plus (off by default)")
    args = parser.parse_args()
    logging.basicConfig(level=logging.WARNING)
    result = asyncio.run(
        sync_catalog(series_ids=args.series_id, limit=args.limit, fetch_covers=not args.no_covers,
                     with_deals=args.deals)
    )
    print(f"status={result.status} series={result.series_processed} failed={result.series_failed} "
          f"new_missing={result.new_missing} new_upcoming={result.new_upcoming} covers={result.covers_cached} "
          f"in {result.duration_seconds}s")
    print("counts:", result.counts)
    for err in result.errors:
        print("error:", err)
    return 0 if result.status == "success" else 1


if __name__ == "__main__":
    sys.exit(main())
