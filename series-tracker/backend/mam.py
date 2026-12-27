"""MyAnonamouse as a second place to find wanted audiobooks (December 27, 2026).

Justin's design:

* a daily look at the audiobooks uploaded since the last look (``mam_recent``), matched here
  against the released missing books;
* a slow search for every released missing book (``mam_search``), spread over MAM_PASS_DAYS;
* a check from a book, for Audiobookshelf admins (it is Justin's account being used).

Results are links to the site. Nothing is downloaded or sent to a client.

Every request goes through :func:`_request`, which keeps the load light: one at a time,
SPACING_SECONDS apart, at most MAM_SEARCHES_PER_DAY in any 24 hours (counted in ``mam_requests``, so
a restart doesn't reset it). After an error everything pauses, so a dead session or a struggling site
isn't asked again every half hour. A new MAM_ID ends the pause.
"""

from __future__ import annotations

import asyncio
import hashlib
import logging
import math
import re
import time
from collections import defaultdict
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field, replace
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

import aiosqlite
import httpx

from backend.availability import (
    BookRef,
    _book_ref,
    _significant,
    _tokens,
    author_key,
    main_title,
    record_check,
    score_release,
    sweep_candidates,
)
from backend.config import Settings
from backend.db import get_write_lock, open_db
from backend.providers.base import HealthResult, ProviderError
from backend.providers.mam import PAGE_SIZE, MamAuthError, MamPage, MamProvider, MamTorrent
from backend.providers.prowlarr import Release
from backend.settings_store import effective_settings, save_setting

logger = logging.getLogger(__name__)

MAM = "mam"
SPACING_SECONDS = 10.0
RESERVED_PER_DAY = 30  # of the daily limit, kept from the slow search for the daily look and manual checks
RUNS_PER_DAY = 48  # mam_search runs every half hour
MAX_PER_RUN = 3
RECENT_MAX_PAGES = 5
RECENT_FIRST_DAYS = 2
RECENT_MAX_DAYS = 7
MANUAL_RECHECK_HOURS = 6
MAX_HITS_KEPT = 15

_PAUSE = {"auth": timedelta(hours=24), "busy": timedelta(hours=12), "other": timedelta(minutes=30)}
_LANGUAGE_CODES = {"en": "ENG", "de": "GER", "fr": "FRE", "es": "SPA", "it": "ITA"}
_DRAMATIZED = re.compile(r"graphic ?audio|dramati[sz]ed", re.IGNORECASE)

_lock = asyncio.Lock()
_last_request = 0.0

SleepFn = Callable[[float], Awaitable[None]]


class MamUnavailable(RuntimeError):
    """No request was sent: paused after an error, or the daily limit is reached."""


# -- state --------------------------------------------------------------------------------------


def _fmt(when: datetime) -> str:
    return when.astimezone(timezone.utc).strftime("%Y-%m-%d %H:%M:%S")


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _parse(value: str) -> datetime:
    return datetime.strptime(value, "%Y-%m-%d %H:%M:%S").replace(tzinfo=timezone.utc)


def _fingerprint(mam_id: str) -> str:
    return hashlib.sha256(mam_id.encode()).hexdigest()[:16]


async def _state(conn: aiosqlite.Connection) -> dict[str, str]:
    cursor = await conn.execute("SELECT key, value FROM mam_state")
    rows = await cursor.fetchall()
    await cursor.close()
    return {r["key"]: r["value"] for r in rows}


async def _set_state(conn: aiosqlite.Connection, **values: str | None) -> None:
    """Caller holds the write lock and commits. None removes the key."""
    for key, value in values.items():
        if value is None:
            await conn.execute("DELETE FROM mam_state WHERE key = ?", (key,))
        else:
            await conn.execute("INSERT OR REPLACE INTO mam_state (key, value) VALUES (?, ?)", (key, value))


async def _count_since(conn: aiosqlite.Connection, since: datetime, kind: str | None = None) -> int:
    cursor = await conn.execute(
        "SELECT count(*) FROM mam_requests WHERE requested_at >= ? AND (? IS NULL OR kind = ?)",
        (_fmt(since), kind, kind))
    count = (await cursor.fetchone())[0]
    await cursor.close()
    return count


def _pause(state: dict[str, str], cfg: Settings) -> str | None:
    """Why requests are paused right now, or None. A changed cookie ends the pause."""
    until = state.get("paused_until")
    if not until or _parse(until) <= _now() or state.get("paused_cookie") != _fingerprint(cfg.MAM_ID):
        return None
    return state.get("paused_reason") or "paused after an error"


# -- the one way out ----------------------------------------------------------------------------


async def _request(conn: aiosqlite.Connection, cfg: Settings, kind: str,
                   call: Callable[[MamProvider], Awaitable[MamPage]],
                   transport: httpx.AsyncBaseTransport | None, sleep: SleepFn) -> MamPage:
    """Send one search, paced and counted. Raises MamUnavailable (not sent) or ProviderError."""
    global _last_request
    async with _lock:
        cfg = await effective_settings(conn, cfg)  # the cookie may have been replaced since the job began
        reason = _pause(await _state(conn), cfg)
        if reason:
            raise MamUnavailable(f"MyAnonamouse is paused: {reason}")
        if await _count_since(conn, _now() - timedelta(days=1)) >= cfg.MAM_SEARCHES_PER_DAY:
            raise MamUnavailable(f"the daily limit of {cfg.MAM_SEARCHES_PER_DAY} MyAnonamouse searches is reached")
        wait = _last_request + SPACING_SECONDS - time.monotonic()
        if _last_request and wait > 0:
            await sleep(wait)
        async with get_write_lock():
            await conn.execute("INSERT INTO mam_requests (kind, requested_at) VALUES (?, ?)", (kind, _fmt(_now())))
            await conn.execute("DELETE FROM mam_requests WHERE requested_at < ?", (_fmt(_now() - timedelta(days=30)),))
            await conn.commit()
        provider = MamProvider(cfg.MAM_ID, transport=transport)
        error: ProviderError | None = None
        page: MamPage | None = None
        try:
            page = await call(provider)
        except ProviderError as exc:
            error = exc
        finally:
            _last_request = time.monotonic()
            await provider.aclose()
        async with get_write_lock():
            if provider.rotated:
                await _save_cookie(conn, cfg, provider.rotated)
            if error is None:
                await _set_state(conn, last_ok_at=_fmt(_now()), last_error=None, paused_until=None,
                                 paused_reason=None, paused_cookie=None)
            else:
                why = "auth" if isinstance(error, MamAuthError) else "busy" if error.http_status == 429 else "other"
                await _set_state(conn, last_error=str(error)[:500], last_error_kind=why,
                                 paused_until=_fmt(_now() + _PAUSE[why]), paused_reason=str(error)[:300],
                                 paused_cookie=_fingerprint(provider.mam_id))
            await conn.commit()
        if error is not None:
            raise error
        assert page is not None
        return page


async def _save_cookie(conn: aiosqlite.Connection, cfg: Settings, value: str) -> None:
    if not cfg.SETTINGS_ENCRYPTION_KEY:
        logger.warning("MyAnonamouse replaced the session cookie, but SETTINGS_ENCRYPTION_KEY is not set, so it can't be saved")
        return
    await save_setting(conn, cfg, "MAM_ID", value, verified=True)


async def test_cookie(conn: aiosqlite.Connection, cfg: Settings, mam_id: str,
                      transport: httpx.AsyncBaseTransport | None = None) -> str:
    """Prove a new cookie works with one small search. Returns the cookie to save (the site may
    have replaced it). Raises ProviderError."""
    global _last_request
    async with _lock:
        async with get_write_lock():
            await conn.execute("INSERT INTO mam_requests (kind, requested_at) VALUES ('test', ?)", (_fmt(_now()),))
            await conn.commit()
        provider = MamProvider(mam_id, transport=transport)
        try:
            await provider.search("", newest_first=True, page_size=5)
        finally:
            _last_request = time.monotonic()
            await provider.aclose()
    async with get_write_lock():
        await _set_state(conn, last_ok_at=_fmt(_now()), last_error=None, paused_until=None,
                         paused_reason=None, paused_cookie=None)
        await conn.commit()
    return provider.mam_id


# -- matching -----------------------------------------------------------------------------------


def _author_names(author_name: str | None) -> list[str]:
    return [n for n in re.split(r"\s*(?:,|&|;|\band\b)\s*", author_name or "") if _tokens(n)]


def build_mam_query(book: BookRef) -> str:
    """Title and surname. Apostrophes stay: the site finds "Archmage's" but not "Archmage s"."""
    title = main_title(book.title, book.series_title).replace("\u2019", "'")
    words = re.sub(r"[^\w' ]+", " ", title.replace("_", " ")).split()
    words = [w.strip("'") for w in words]
    first_author = next(iter(_author_names(book.author_name)), None)
    return " ".join(w for w in [*words, author_key(first_author)] if w)


def _matching_author(book: BookRef, authors: list[str]) -> str | None:
    """The book's author that the upload lists: same surname and first initial ("J.N. Chaney" is "JN Chaney"; "Ann Smith" isn't "Bob Smith")."""
    for name in _author_names(book.author_name):
        for other in authors:
            a, b = _tokens(name), _tokens(other)
            if a == b or (a and b and author_key(name) == author_key(other)
                          and (len(a) == 1 or len(b) == 1 or a[0][0] == b[0][0])):
                return name
    return None


def _covers(position: str, sequence: float) -> bool | None:
    """Whether a position as written ("2", "2.5", "1-3") includes this book; None when unreadable."""
    numbers = re.findall(r"\d+(?:\.\d+)?", position)
    if not numbers:
        return None
    values = [float(n) for n in numbers]
    if "-" in position and len(values) == 2:
        return values[0] <= sequence <= values[1]
    return sequence in values


def display_name(torrent: MamTorrent) -> str:
    series = ", ".join(f"{name} {pos}".strip() for name, pos in torrent.series[:2])
    parts = [", ".join(torrent.authors[:3]), series, torrent.title]
    name = " - ".join(p for p in parts if p)
    if torrent.filetype:
        name += f" [{torrent.filetype.upper()}]"
    if torrent.narrators:
        name += f", read by {', '.join(torrent.narrators[:3])}"
    return name


def score_torrent(book: BookRef, torrent: MamTorrent, languages: frozenset[str] = frozenset()) -> float | None:
    """How well an upload matches the book, or None.

    The site has separate title, author and series fields, so this checks them one by one and leaves
    the shared title rules (volumes, parts, editions) to availability.score_release."""
    if languages and torrent.language and torrent.language not in languages:
        return None
    if torrent.authors:
        author = _matching_author(book, torrent.authors)
        if author is None:
            return None
        book = replace(book, author_name=author)
    title_words = {w for w in _significant(main_title(book.title, book.series_title)) if len(w) > 1 and not w.isdigit()}
    if not title_words <= set(_tokens(torrent.title)):
        return None  # the series name alone doesn't make it this book
    series_words = set(_significant(book.series_title or ""))
    same_series = [(n, p) for n, p in torrent.series if series_words and series_words == set(_significant(n))]
    if book.sequence is not None and title_words <= series_words:
        # Named after its series, so the title can't tell the volumes apart: the position must.
        covered = [_covers(p, book.sequence) for _, p in same_series]
        if False in covered and True not in covered:
            return None
    positions = " ".join(f"{n} {p}" if re.fullmatch(r"\d+", p) else n for n, p in (same_series or torrent.series[:1]))
    drama = "dramatized" if _DRAMATIZED.search(f"{torrent.tags} {' '.join(torrent.narrators)}") else ""
    name = f"{' '.join(torrent.authors)} - {positions} - {torrent.title} {drama} audiobook"
    return score_release(book, name)


def _release(torrent: MamTorrent) -> Release:
    return Release(guid=f"mam:{torrent.id}", title=display_name(torrent), indexer=None, indexer_id=None,
                   size_bytes=torrent.size_bytes,
                   publish_date=torrent.added.replace(" ", "T") + "Z" if torrent.added else None,
                   grabs=torrent.completed, info_url=torrent.url, download_url=None, protocol="torrent", categories=[])


def _languages(cfg: Settings) -> frozenset[str]:
    codes = [_LANGUAGE_CODES.get(lang) for lang in cfg.allowed_languages_list]
    return frozenset(c for c in codes if c) if all(codes) else frozenset()


def match_torrents(book: BookRef, torrents: list[MamTorrent], languages: frozenset[str]) -> list[tuple[Release, float]]:
    scored = {t.id: (_release(t), s) for t in torrents if (s := score_torrent(book, t, languages)) is not None}
    return sorted(scored.values(), key=lambda p: (-p[1], -(p[0].grabs or 0)))[:MAX_HITS_KEPT]


# -- searches -----------------------------------------------------------------------------------


async def _search_book(conn: aiosqlite.Connection, cfg: Settings, book: BookRef, kind: str,
                       transport: httpx.AsyncBaseTransport | None, sleep: SleepFn) -> int:
    """Search one book and store the outcome. Returns the number of matches."""
    query = build_mam_query(book)
    page = await _request(conn, cfg, kind, lambda p: p.search(query), transport, sleep)
    hits = match_torrents(book, page.torrents, _languages(cfg))
    async with get_write_lock():
        await record_check(conn, book.id, MAM, query, page.returned, hits, None)
        await conn.commit()
    return len(hits)


async def check_book(conn: aiosqlite.Connection, cfg: Settings, book_id: str,
                     transport: httpx.AsyncBaseTransport | None = None, sleep: SleepFn = asyncio.sleep) -> None:
    """The check from a book. Raises LookupError, MamUnavailable or ProviderError."""
    book = await _book_ref(conn, book_id)
    if book is None:
        raise LookupError("book not found")
    cursor = await conn.execute(
        "SELECT 1 FROM availability_checks WHERE book_id = ? AND source = ? AND checked_at > ?",
        (book_id, MAM, _fmt(_now() - timedelta(hours=MANUAL_RECHECK_HOURS))))
    recent = await cursor.fetchone()
    await cursor.close()
    if recent:
        raise MamUnavailable(f"this book was checked on MyAnonamouse in the last {MANUAL_RECHECK_HOURS} hours")
    await _search_book(conn, cfg, book, "manual", transport, sleep)


@dataclass
class MamResult:
    searched: int = 0
    found: int = 0
    uploads_seen: int = 0
    truncated: bool = False
    stopped_early: str | None = None
    skipped: str | None = None
    found_titles: list[str] = field(default_factory=list)


async def _wanted_count(conn: aiosqlite.Connection) -> int:
    cursor = await conn.execute("SELECT count(*) FROM v_missing_books WHERE release_status = 'released'")
    count = (await cursor.fetchone())[0]
    await cursor.close()
    return count


def daily_target(wanted: int, cfg: Settings) -> int:
    """Slow-search books a day that cover the whole list in MAM_PASS_DAYS, within the daily limit."""
    return max(0, min(math.ceil(wanted / cfg.MAM_PASS_DAYS), cfg.MAM_SEARCHES_PER_DAY - RESERVED_PER_DAY))


async def rolling_search(db_path: str | Path, cfg: Settings, transport: httpx.AsyncBaseTransport | None = None,
                         sleep: SleepFn = asyncio.sleep, now: datetime | None = None) -> MamResult:
    """One half-hourly step of the slow search: only as many books as keep today on schedule."""
    result = MamResult()
    if not cfg.mam_configured:
        result.skipped = "MAM_ID is not set"
        return result
    local = (now or _now()).astimezone(ZoneInfo(cfg.TZ))
    midnight = local.replace(hour=0, minute=0, second=0, microsecond=0)
    async with open_db(db_path) as conn:
        target = daily_target(await _wanted_count(conn), cfg)
        runs_so_far = local.hour * 2 + local.minute // 30 + 1
        due = math.ceil(target * runs_so_far / RUNS_PER_DAY) - await _count_since(conn, midnight, "rolling")
        books = await sweep_candidates(conn, MAM, cfg.MAM_PASS_DAYS, max(0, min(due, MAX_PER_RUN)))
        for book in books:
            try:
                matches = await _search_book(conn, cfg, book, "rolling", transport, sleep)
            except (MamUnavailable, ProviderError) as exc:
                result.stopped_early = str(exc)[:300]
                break
            result.searched += 1
            if matches:
                result.found += 1
                result.found_titles.append(book.title)
    return result


def match_uploads(books: list[BookRef], torrents: list[MamTorrent],
                  languages: frozenset[str]) -> dict[str, list[tuple[Release, float]]]:
    """Which wanted books the uploads match. Books are looked up by their longest title word, so the
    whole list isn't scored against every upload."""
    by_word: dict[str, list[BookRef]] = defaultdict(list)
    for book in books:
        words = [w for w in _significant(main_title(book.title, book.series_title)) if len(w) > 1 and not w.isdigit()]
        by_word[max(words, key=len) if words else ""].append(book)
    candidates: dict[str, tuple[BookRef, list[MamTorrent]]] = {}
    for torrent in torrents:
        for word in {"", *_tokens(torrent.title)}:
            for book in by_word.get(word, ()):
                candidates.setdefault(book.id, (book, []))[1].append(torrent)
    matched = {book_id: match_torrents(book, found, languages) for book_id, (book, found) in candidates.items()}
    return {book_id: hits for book_id, hits in matched.items() if hits}


async def scan_recent(db_path: str | Path, cfg: Settings, transport: httpx.AsyncBaseTransport | None = None,
                      sleep: SleepFn = asyncio.sleep) -> MamResult:
    """The daily look at audiobooks uploaded since the last one, matched against the missing books."""
    result = MamResult()
    if not cfg.mam_configured:
        result.skipped = "MAM_ID is not set"
        return result
    async with open_db(db_path) as conn:
        started = _now()
        last = (await _state(conn)).get("last_recent_scan")
        # An hour of overlap for uploads still being indexed; startDate is a whole day anyway.
        since = _parse(last) - timedelta(hours=1) if last else started - timedelta(days=RECENT_FIRST_DAYS)
        start_date = max(since, started - timedelta(days=RECENT_MAX_DAYS)).strftime("%Y-%m-%d")
        torrents: list[MamTorrent] = []
        offset = 0
        for page_number in range(RECENT_MAX_PAGES):
            def call(provider: MamProvider, offset: int = offset) -> Awaitable[MamPage]:
                return provider.search("", start_date=start_date, newest_first=True, offset=offset)

            try:
                page = await _request(conn, cfg, "recent", call, transport, sleep)
            except (MamUnavailable, ProviderError) as exc:
                result.stopped_early = str(exc)[:300]
                break
            result.searched += 1
            torrents += page.torrents
            offset += page.returned
            more = offset < page.total if page.total is not None else page.returned >= PAGE_SIZE
            if not page.returned or not more:
                break
            result.truncated = page_number == RECENT_MAX_PAGES - 1
        result.uploads_seen = len({t.id for t in torrents})
        cursor = await conn.execute(
            "SELECT id, title, author_name, series_title, edition_type, effective_sequence FROM v_missing_books "
            "WHERE release_status = 'released'")
        books = [BookRef(r["id"], r["title"], r["author_name"], r["series_title"], r["edition_type"],
                         r["effective_sequence"]) for r in await cursor.fetchall()]
        await cursor.close()
        matched = await asyncio.to_thread(match_uploads, books, torrents, _languages(cfg))
        titles = {b.id: b.title for b in books}
        async with get_write_lock():
            for book_id, hits in matched.items():
                await _add_hits(conn, book_id, hits)
            if result.stopped_early is None:  # otherwise tomorrow's look starts from the same day again
                await _set_state(conn, last_recent_scan=_fmt(started))
            await conn.commit()
        result.found = len(matched)
        result.found_titles = [titles[b] for b in matched][:20]
    return result


async def _add_hits(conn: aiosqlite.Connection, book_id: str, hits: list[tuple[Release, float]]) -> None:
    """Add uploads to a book's stored matches, keeping the ones its own search found."""
    for rel, score in hits:
        await conn.execute(
            """INSERT OR REPLACE INTO availability_hits (book_id, source, guid, title, size_bytes, publish_date, grabs, score, info_url)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            (book_id, MAM, rel.guid, rel.title, rel.size_bytes, rel.publish_date, rel.grabs, score, rel.info_url))
    await conn.execute(
        """INSERT INTO availability_checks (book_id, source, checked_at, query, status, result_count, match_count)
           VALUES (?1, ?2, ?3, NULL, 'found', ?4, ?4)
           ON CONFLICT(book_id, source) DO UPDATE SET status = 'found', error = NULL,
               match_count = (SELECT count(*) FROM availability_hits WHERE book_id = ?1 AND source = ?2)""",
        (book_id, MAM, _fmt(_now()), len(hits)))


# -- status -------------------------------------------------------------------------------------


async def mam_status(conn: aiosqlite.Connection, cfg: Settings) -> dict[str, Any]:
    cursor = await conn.execute(
        """SELECT count(*) AS wanted, sum(c.checked_at IS NOT NULL) AS checked, sum(c.match_count > 0) AS found
           FROM v_missing_books m LEFT JOIN availability_checks c ON c.book_id = m.id AND c.source = ?
           WHERE m.release_status = 'released'""", (MAM,))
    row = await cursor.fetchone()
    await cursor.close()
    state = await _state(conn)
    return {"configured": cfg.mam_configured, "wanted": row["wanted"] or 0, "checked": row["checked"] or 0,
            "found": row["found"] or 0, "pass_days": cfg.MAM_PASS_DAYS,
            "searches_today": await _count_since(conn, _now() - timedelta(days=1)),
            "daily_limit": cfg.MAM_SEARCHES_PER_DAY, "last_recent_scan": state.get("last_recent_scan"),
            "paused": _pause(state, cfg)}


async def mam_health(conn: aiosqlite.Connection, cfg: Settings) -> HealthResult | None:
    """Health from the last real answer. Probing the site every few hours would only add load."""
    if not cfg.mam_configured:
        return None
    state = await _state(conn)
    error = state.get("last_error")
    if error:
        status = "broken" if state.get("last_error_kind") == "auth" else "degraded"
        return HealthResult(MamProvider.name, status, None, True, error)
    return HealthResult(MamProvider.name, "healthy", 200) if state.get("last_ok_at") else None
