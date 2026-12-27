"""MyAnonamouse as a second place to find wanted audiobooks (December 27, 2026).

Justin's design:

* a daily look at the audiobooks uploaded since the last look (``mam_recent``), matched here
  against the released missing books;
* a slow search for every released missing book (``mam_search``), spread over MAM_PASS_DAYS;
* a check from a book, for Audiobookshelf admins (it is Justin's account being used).

Results are links to the site. Nothing is downloaded or sent to a client.

Every request goes through :func:`_send`, which keeps the load light: one at a time,
SPACING_SECONDS apart, at most MAM_SEARCHES_PER_DAY in any 24 hours (counted in ``mam_requests``, so
a restart doesn't reset it). After an error everything pauses, so a dead session or a struggling site
isn't asked again every half hour. The wait grows with each failure in a row. A new MAM_ID ends a
pause only when the site had refused the old one.

Too many errors in 48 hours (:func:`_turn_off_after`) turn every search off until an admin has looked
at them and turned it back on (:func:`resume`). That is kept in ``mam_state``, so a restart doesn't
end it. An error answer about one book stops counting once another search works
(:func:`_excuse_book_errors`).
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
    _POSITION,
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
from backend.crypto import SettingsCryptoError
from backend.db import get_write_lock, open_db
from backend.providers.base import HealthResult, ProviderError
from backend.providers.mam import PAGE_SIZE, MamAuthError, MamPage, MamProvider, MamTorrent
from backend.providers.prowlarr import Release
from backend.settings_store import effective_settings, save_setting

logger = logging.getLogger(__name__)

MAM = "mam"
SPACING_SECONDS = 10.0
RESERVED_PER_DAY = 30  # of the daily limit (at most half of it), kept from the slow search for the daily look and manual checks
RUNS_PER_DAY = 48  # mam_search runs every half hour
MAX_PER_RUN = 3
RECENT_MAX_PAGES = 5
RECENT_FIRST_DAYS = 2
RECENT_MAX_DAYS = 7
FAILED_AGAIN_DAYS = 7  # a book the site couldn't answer for is searched again after this long
MANUAL_RECHECK_HOURS = 6
MAX_HITS_KEPT = 15

_PAUSE = {"auth": timedelta(hours=24), "busy": timedelta(hours=12)}
# Any other error: the first failure in a row, the second...
_PAUSE_OTHER = (timedelta(minutes=25), timedelta(hours=1), timedelta(hours=3), timedelta(hours=6), timedelta(hours=12))
ERROR_WINDOW_HOURS = 48
MAX_ERRORS = 6  # this many failed requests in the window turn the search off
MAX_SERIOUS_ERRORS = 2  # or this many refused sessions or "slow down" answers, which risk the account
OFF = "MyAnonamouse search is off after repeated errors. An admin can turn it back on in Settings, Jobs & backups"
_NO_ERROR = dict.fromkeys(("last_error", "last_error_kind", "query_errors", "fails_in_row", "paused_until", "paused_reason",
                           "paused_cookie"))
_LANGUAGE_CODES = {"en": "ENG", "de": "GER", "fr": "FRE", "es": "SPA", "it": "ITA"}
_DRAMATIZED = re.compile(r"graphic ?audio|dramati[sz]ed|full[ -]?cast", re.IGNORECASE)
_ABRIDGED = re.compile(r"(?<!un-)(?<!un )\babridged\b", re.IGNORECASE)
UPLOAD = "new upload"  # availability_hits.indexer of a match from the daily look
UPLOAD_KEPT_DAYS = 60
ERRORS_KEPT_DAYS = 90

_lock = asyncio.Lock()
_last_request = 0.0

SleepFn = Callable[[float], Awaitable[None]]


class MamUnavailable(RuntimeError):
    """No request was sent: turned off, paused after an error, or the daily limit is reached."""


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


def _pause(state: dict[str, str], mam_id: str) -> str | None:
    """Why requests are paused right now, or None. A changed cookie ends the pause after a refusal, but
    not one after the site asked for fewer requests or was in trouble."""
    until = state.get("paused_until")
    if not until or _parse(until) <= _now():
        return None
    if state.get("last_error_kind") == "auth" and state.get("paused_cookie") != _fingerprint(mam_id):
        return None
    return state.get("paused_reason") or "paused after an error"


# -- the one way out ----------------------------------------------------------------------------


async def _send(conn: aiosqlite.Connection, limit: int, kind: str, mam_id: str,
                call: Callable[[MamProvider], Awaitable[MamPage]], transport: httpx.AsyncBaseTransport | None,
                sleep: SleepFn) -> tuple[MamPage | ProviderError, str | None]:
    """One counted, spaced request. Returns the answer or the error, and any replacement cookie.
    Caller holds _lock. Raises MamUnavailable at the daily limit."""
    global _last_request
    if await _count_since(conn, _now() - timedelta(days=1)) >= limit:
        raise MamUnavailable(f"the daily limit of {limit} MyAnonamouse searches is reached")
    wait = _last_request + SPACING_SECONDS - time.monotonic()
    if _last_request and wait > 0:
        await sleep(wait)
    async with get_write_lock():
        await conn.execute("INSERT INTO mam_requests (kind, requested_at) VALUES (?, ?)", (kind, _fmt(_now())))
        await conn.execute("DELETE FROM mam_requests WHERE requested_at < ?", (_fmt(_now() - timedelta(days=30)),))
        await conn.commit()
    provider = MamProvider(mam_id, transport=transport)
    try:
        return await call(provider), provider.rotated
    except ProviderError as exc:
        return exc, provider.rotated
    finally:
        _last_request = time.monotonic()
        await provider.aclose()


async def _request(conn: aiosqlite.Connection, base: Settings, kind: str,
                   call: Callable[[MamProvider], Awaitable[MamPage]],
                   transport: httpx.AsyncBaseTransport | None, sleep: SleepFn) -> MamPage:
    """Send one search, paced and counted. Raises MamUnavailable (not sent) or ProviderError.

    ``base`` is the .env settings: the saved cookie is read again for every request, so one that was
    cleared or replaced while a job runs is never used again."""
    async with _lock:
        cfg = await effective_settings(conn, base)
        if not cfg.mam_configured:
            raise MamUnavailable("MAM_ID is not set")
        state = await _state(conn)
        if state.get("off_at"):
            raise MamUnavailable(OFF)
        reason = _pause(state, cfg.MAM_ID)
        if reason:
            raise MamUnavailable(f"MyAnonamouse is paused: {reason}")
        answer, rotated = await _send(conn, cfg.MAM_SEARCHES_PER_DAY, kind, cfg.MAM_ID, call, transport, sleep)
        async with get_write_lock():
            cookie = cfg.MAM_ID
            # A refusal can carry a signed-out cookie, which must not replace the good one. Nor may an
            # answer undo a clear or a change made while it was on its way.
            if (rotated and not isinstance(answer, MamAuthError)
                    and (await effective_settings(conn, base)).MAM_ID == cookie
                    and await _save_cookie(conn, base, rotated)):
                cookie = rotated
            if isinstance(answer, ProviderError):
                await _log_error(conn, kind, str(answer), answer.http_status, _severity(answer))
                await _turn_off_after(conn, state)
            if not isinstance(answer, ProviderError):
                await _excuse_book_errors(conn)
                await _set_state(conn, last_ok_at=_fmt(_now()), **_NO_ERROR)
            elif _about_the_query(answer) and not state.get("query_errors"):
                # One search the site can't answer is that book's problem. A second in a row isn't.
                await _set_state(conn, query_errors="1")
            else:
                await _record_error(conn, answer, cookie)
            await conn.commit()
        if isinstance(answer, ProviderError):
            raise answer
        return answer


async def _record_error(conn: aiosqlite.Connection, error: ProviderError, cookie: str) -> None:
    """Remember the error and pause. Caller holds the write lock and commits."""
    why = "auth" if isinstance(error, MamAuthError) else "busy" if error.http_status == 429 else "other"
    fails = int((await _state(conn)).get("fails_in_row", "0"))
    pause = _PAUSE.get(why) or _PAUSE_OTHER[min(fails, len(_PAUSE_OTHER) - 1)]
    await _set_state(conn, last_error=str(error)[:500], last_error_kind=why, fails_in_row=str(fails + 1),
                     paused_until=_fmt(_now() + pause), paused_reason=str(error)[:300], paused_cookie=_fingerprint(cookie))


async def _excuse_book_errors(conn: aiosqlite.Connection) -> None:
    """A search just worked, so book searches the site was up for but couldn't answer are about those
    books: they stay on the admins' list but no longer count towards the shutoff. Refusals, "slow down"
    answers, outages and failed looks at the new uploads keep counting. Caller holds the write lock and
    commits."""
    await conn.execute("UPDATE mam_errors SET severity = NULL WHERE severity = 'failed' AND http_status = 200 "
                       "AND kind IN ('rolling', 'manual')")


def _severity(error: ProviderError) -> str:
    return "serious" if isinstance(error, MamAuthError) or error.http_status == 429 else "failed"


async def _turn_off_after(conn: aiosqlite.Connection, state: dict[str, str]) -> None:
    """Turn every search off when the errors since the last review reach a limit. Caller holds the write
    lock and commits."""
    cursor = await conn.execute(
        "SELECT count(*), coalesce(sum(severity = 'serious'), 0) FROM mam_errors "
        "WHERE severity IS NOT NULL AND id > ? AND occurred_at >= ?",
        (int(state.get("reviewed_error_id", "0")), _fmt(_now() - timedelta(hours=ERROR_WINDOW_HOURS))))
    errors, serious = await cursor.fetchone()
    await cursor.close()
    if serious >= MAX_SERIOUS_ERRORS:
        reason = f"the site refused the session or asked for fewer requests {serious} times in {ERROR_WINDOW_HOURS} hours"
    elif errors >= MAX_ERRORS:
        reason = f"{errors} searches failed in {ERROR_WINDOW_HOURS} hours"
    else:
        return
    logger.warning("MyAnonamouse search turned off: %s", reason)
    await _set_state(conn, off_at=_fmt(_now()), off_reason=reason)


async def resume(conn: aiosqlite.Connection) -> bool:
    """An admin has looked at the errors: search again, and count from zero. Caller holds the write lock
    and commits. Returns False when it wasn't off. A wait the site itself asked for (429) still runs out."""
    state = await _state(conn)
    if not state.get("off_at"):
        return False
    cursor = await conn.execute("SELECT coalesce(max(id), 0) FROM mam_errors")
    newest = (await cursor.fetchone())[0]
    await cursor.close()
    await _set_state(conn, off_at=None, off_reason=None, reviewed_error_id=str(newest))
    if state.get("last_error_kind") != "busy":
        await _set_state(conn, **_NO_ERROR)
    return True


async def _log_error(conn: aiosqlite.Connection, kind: str, message: str, http_status: int | None = None,
                     severity: str | None = None) -> None:
    """Keep an error for the admins' list. Caller holds the write lock and commits."""
    logger.warning("MyAnonamouse %s search: %s", kind, message)
    await conn.execute("INSERT INTO mam_errors (occurred_at, kind, http_status, message, severity) VALUES (?, ?, ?, ?, ?)",
                       (_fmt(_now()), kind, http_status, message[:500], severity))
    await conn.execute("DELETE FROM mam_errors WHERE occurred_at < ?", (_fmt(_now() - timedelta(days=ERRORS_KEPT_DAYS)),))


async def recent_errors(conn: aiosqlite.Connection, limit: int = 20) -> list[dict[str, Any]]:
    cursor = await conn.execute(
        "SELECT id, occurred_at, kind, http_status, message FROM mam_errors ORDER BY id DESC LIMIT ?", (limit,))
    rows = await cursor.fetchall()
    await cursor.close()
    return [dict(r) for r in rows]


def _about_the_query(error: ProviderError) -> bool:
    """The site was up and signed in, and answered with an error message or an odd shape."""
    return not isinstance(error, MamAuthError) and error.http_status == 200


async def _save_cookie(conn: aiosqlite.Connection, cfg: Settings, value: str) -> bool:
    try:
        if cfg.SETTINGS_ENCRYPTION_KEY:
            await save_setting(conn, cfg, "MAM_ID", value, verified=True)
            return True
    except SettingsCryptoError:
        pass
    logger.warning("MyAnonamouse replaced the session cookie, but it can't be saved without a valid SETTINGS_ENCRYPTION_KEY")
    return False


async def test_cookie(conn: aiosqlite.Connection, base: Settings, mam_id: str,
                      transport: httpx.AsyncBaseTransport | None = None, sleep: SleepFn = asyncio.sleep) -> str:
    """Prove a new cookie works with one small search. Returns the cookie to save (the site may have
    replaced it). Raises MamUnavailable or ProviderError.

    Works while the search is off or the old cookie is refused, since a new one may be the fix, but not
    during a pause the site needs. It never turns the search back on, and its errors don't count."""
    async with _lock:
        state = await _state(conn)
        if (reason := _pause(state, mam_id)) and state.get("last_error_kind") != "auth":
            minutes = math.ceil((_parse(state["paused_until"]) - _now()).total_seconds() / 60)
            wait = f"{minutes} minutes" if minutes < 90 else f"{round(minutes / 60)} hours"
            raise MamUnavailable(f"MyAnonamouse is paused ({reason}). Try again in about {wait}")
        answer, rotated = await _send(conn, base.MAM_SEARCHES_PER_DAY, "test", mam_id,
                                      lambda p: p.search("", newest_first=True, page_size=5), transport, sleep)
        if isinstance(answer, ProviderError):
            saved = (await effective_settings(conn, base)).MAM_ID
            async with get_write_lock():
                await _log_error(conn, "test", str(answer), answer.http_status)
                # A refused cookie says nothing about the saved one. A site in trouble does.
                if not isinstance(answer, MamAuthError):
                    await _record_error(conn, answer, saved)
                await conn.commit()
            raise answer
        async with get_write_lock():
            await _set_state(conn, last_ok_at=_fmt(_now()), **_NO_ERROR)
            await conn.commit()
    return rotated or mam_id


# -- matching -----------------------------------------------------------------------------------


def _author_names(author_name: str | None) -> list[str]:
    return [n for n in re.split(r"\s*(?:,|&|;|\band\b)\s*", author_name or "") if _tokens(n)]


def _words(text: str) -> list[str]:
    """Words for the site's search. Apostrophes stay: it finds "Archmage's" but not "Archmage s"."""
    text = re.sub(r"[^\w' ]+", " ", text.replace("\u2019", "'").replace("_", " "))
    return [w for w in (w.strip("'") for w in text.split()) if w]


def _surname(author_name: str) -> str:
    """The surname as written: "O'Brien", where author_key gives "obrien"."""
    words = [w for w in _words(author_name) if len(w) > 1 and w.lower() not in ("jr", "sr", "ii", "iii")]
    return words[-1] if words else ""


def build_mam_query(book: BookRef) -> str:
    """Title and surname. With several authors the upload may list any of them, so a title that can
    stand on its own is searched without one."""
    title = main_title(book.title, book.series_title)
    authors = _author_names(book.author_name)
    if len(authors) > 1 and len(_significant(title)) > 1:
        authors = []
    return " ".join([*_words(title), *filter(None, map(_surname, authors[:1]))])


def _matching_author(book: BookRef, authors: list[str]) -> str | None:
    """The book's author that the upload lists: the same words in any order ("Liu Cixin"), or the same
    surname and first initial ("J.N. Chaney" is "JN Chaney"; "Ann Smith" isn't "Bob Smith")."""
    for name in _author_names(book.author_name):
        for other in authors:
            a, b = _tokens(name), _tokens(other)
            if sorted(a) == sorted(b) or (a and b and author_key(name) == author_key(other)
                          and (len(a) == 1 or len(b) == 1 or a[0][0] == b[0][0])):
                return name
    return None


def _covers(position: str, sequence: float) -> bool | None:
    """Whether a position as written ("2", "2.5", "1-3", "1-3, 5") includes this book; None when unreadable."""
    found = False
    for part in re.sub(r"\s*[-\u2010-\u2015]\s*|\s+to\s+", "-", position).split(","):
        values = [float(n) for n in re.findall(r"\d+(?:\.\d+)?", part)]
        found = found or bool(values)
        if "-" in part and len(values) == 2 and values[0] <= sequence <= values[1] or sequence in values:
            return True
    return False if found else None


def display_name(torrent: MamTorrent) -> str:
    series = ", ".join(f"{name} {pos}".strip() for name, pos in torrent.series[:2])
    parts = [", ".join(torrent.authors[:3]), series, torrent.title]
    name = " - ".join(p for p in parts if p)
    if torrent.filetype:
        name += f" [{torrent.filetype.upper()}]"
    if torrent.narrators:
        name += f", read by {', '.join(torrent.narrators[:3])}"
    return name


def _title_words(book: BookRef) -> tuple[set[str], set[str]]:
    """The words an upload's title must have, and the ones it may leave to the series field: the "book"
    of "..., Book 2", but not of "The Book of ..."."""
    title = main_title(book.title, book.series_title)
    position = {m.group(0).split()[0] for m in _POSITION.finditer(" ".join(_tokens(title)))}
    words = {w for w in _significant(title) if len(w) > 1 and not w.isdigit()}
    return words - position, position


def score_torrent(book: BookRef, torrent: MamTorrent, languages: frozenset[str] = frozenset()) -> float | None:
    """How well an upload matches the book, or None.

    The site has separate title, author and series fields, so this checks them one by one and leaves
    the shared title rules (volumes, parts, editions) to availability.score_release."""
    if languages and torrent.language and torrent.language not in languages:
        return None
    title_words, position_words = _title_words(book)
    if not title_words <= set(_tokens(torrent.title)):
        return None  # the series name alone doesn't make it this book
    series_words = set(_significant(book.series_title or ""))
    same_series = [(n, p) for n, p in torrent.series if series_words and series_words == set(_significant(n))]
    if torrent.authors:
        author = _matching_author(book, torrent.authors)
        if author is not None:
            book = replace(book, author_name=author)
        elif book.sequence is None or not any(_covers(p, book.sequence) for _, p in same_series):
            return None  # a pen name is fine when title, series and position all agree
    extras = sorted(position_words)
    if book.sequence is not None and title_words <= series_words:
        # Named after its series, so the title can't tell the volumes apart: the position must.
        covered = [_covers(p, book.sequence) for _, p in same_series]
        if False in covered and True not in covered:
            return None
        if True in covered and book.sequence == int(book.sequence):
            extras.append(f"book {int(book.sequence)}")  # "1-3" holds book 2, but names only 1 and 3
    positions = " ".join(f"{n} {p}" if re.fullmatch(r"\d+", p) else n for n, p in (same_series or torrent.series[:1]))
    # Free-text tags aren't scored whole: only what they say about the edition.
    if _DRAMATIZED.search(f"{torrent.tags} {' '.join(torrent.narrators)}"):
        extras.append("dramatized")
    if _ABRIDGED.search(torrent.tags):
        extras.append("abridged")
    name = f"{' '.join(torrent.authors)} - {positions} - {torrent.title} {' '.join(extras)} audiobook"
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


async def _search_book(conn: aiosqlite.Connection, base: Settings, book: BookRef, kind: str,
                       transport: httpx.AsyncBaseTransport | None, sleep: SleepFn) -> int:
    """Search one book and store the outcome. Returns the number of matches."""
    query = build_mam_query(book)
    try:
        page = await _request(conn, base, kind, lambda p: p.search(query), transport, sleep)
    except ProviderError as exc:
        if _about_the_query(exc):  # stored, so the slow search moves on to other books
            async with get_write_lock():
                if await _book_exists(conn, book.id):
                    await record_check(conn, book.id, MAM, query, 0, [], str(exc))
                await conn.commit()
        raise
    hits = match_torrents(book, page.torrents, _languages(base))
    async with get_write_lock():
        if not await _book_exists(conn, book.id):
            return 0
        kept = await _uploads_to_keep(conn, book.id, {f"mam:{i}" for i in page.ids})
        await record_check(conn, book.id, MAM, query, page.returned, hits + kept, None)
        await conn.commit()
    return len(hits)


async def _book_exists(conn: aiosqlite.Connection, book_id: str) -> bool:
    """A library or catalog sync can remove a book while its search is out. Caller holds the write lock."""
    cursor = await conn.execute("SELECT 1 FROM books WHERE id = ?", (book_id,))
    row = await cursor.fetchone()
    await cursor.close()
    return row is not None


async def _uploads_to_keep(conn: aiosqlite.Connection, book_id: str, returned: set[str]) -> list[tuple[Release, float]]:
    """Recent matches from the daily look that the book's own search didn't return at all. One it
    returned was judged again, so it isn't kept if it no longer matches."""
    cursor = await conn.execute(
        "SELECT * FROM availability_hits WHERE book_id = ? AND source = ? AND indexer = ? AND publish_date > ?",
        (book_id, MAM, UPLOAD, (_now() - timedelta(days=UPLOAD_KEPT_DAYS)).strftime("%Y-%m-%d")))
    rows = await cursor.fetchall()
    await cursor.close()
    return [(Release(guid=r["guid"], title=r["title"], indexer=UPLOAD, indexer_id=None, size_bytes=r["size_bytes"],
                     publish_date=r["publish_date"], grabs=r["grabs"], info_url=r["info_url"], download_url=None,
                     protocol="torrent", categories=[]), r["score"]) for r in rows if r["guid"] not in returned]


async def check_book(conn: aiosqlite.Connection, base: Settings, book_id: str,
                     transport: httpx.AsyncBaseTransport | None = None, sleep: SleepFn = asyncio.sleep) -> None:
    """The check from a book. Raises LookupError, MamUnavailable or ProviderError."""
    book = await _book_ref(conn, book_id)
    if book is None:
        raise LookupError("book not found")
    cursor = await conn.execute(
        "SELECT 1 FROM availability_checks WHERE book_id = ? AND source = ? AND query IS NOT NULL AND checked_at > ?",
        (book_id, MAM, _fmt(_now() - timedelta(hours=MANUAL_RECHECK_HOURS))))
    recent = await cursor.fetchone()
    await cursor.close()
    if recent:
        raise MamUnavailable(f"this book was checked on MyAnonamouse in the last {MANUAL_RECHECK_HOURS} hours")
    await _search_book(conn, base, book, "manual", transport, sleep)


@dataclass
class MamResult:
    searched: int = 0
    found: int = 0
    failed: int = 0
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
    limit = cfg.MAM_SEARCHES_PER_DAY
    return max(0, min(math.ceil(wanted / cfg.MAM_PASS_DAYS), limit - min(RESERVED_PER_DAY, limit // 2)))


async def rolling_search(db_path: str | Path, base: Settings, transport: httpx.AsyncBaseTransport | None = None,
                         sleep: SleepFn = asyncio.sleep, now: datetime | None = None) -> MamResult:
    """One half-hourly step of the slow search: only as many books as keep today on schedule."""
    result = MamResult()
    local = (now or _now()).astimezone(ZoneInfo(base.TZ))
    midnight = local.replace(hour=0, minute=0, second=0, microsecond=0)
    async with open_db(db_path) as conn:
        cfg = await effective_settings(conn, base)
        if not cfg.mam_configured:
            result.skipped = "MAM_ID is not set"
            return result
        if (await _state(conn)).get("off_at"):
            result.skipped = "off after repeated errors"
            return result
        target = daily_target(await _wanted_count(conn), cfg)
        runs_so_far = local.hour * 2 + local.minute // 30 + 1
        due = math.ceil(target * runs_so_far / RUNS_PER_DAY) - await _count_since(conn, midnight, "rolling")
        books = await sweep_candidates(conn, MAM, cfg.MAM_PASS_DAYS, max(0, min(due, MAX_PER_RUN)),
                                       failed_after_days=FAILED_AGAIN_DAYS)
        for book in books:
            try:
                matches = await _search_book(conn, base, book, "rolling", transport, sleep)
            except (MamUnavailable, ProviderError) as exc:
                result.failed += isinstance(exc, ProviderError)
                if isinstance(exc, ProviderError) and _about_the_query(exc):
                    continue  # a second in a row pauses everything, which stops the next one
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
        words, _ = _title_words(book)
        by_word[max(sorted(words), key=len) if words else ""].append(book)
    candidates: dict[str, tuple[BookRef, list[MamTorrent]]] = {}
    for torrent in torrents:
        for word in {"", *_tokens(torrent.title)}:
            for book in by_word.get(word, ()):
                candidates.setdefault(book.id, (book, []))[1].append(torrent)
    matched = {book_id: match_torrents(book, found, languages) for book_id, (book, found) in candidates.items()}
    return {book_id: hits for book_id, hits in matched.items() if hits}


async def _read_uploads(conn: aiosqlite.Connection, base: Settings, start_date: str, end_date: str, pages: int,
                        result: MamResult, transport: httpx.AsyncBaseTransport | None,
                        sleep: SleepFn) -> tuple[list[MamTorrent], bool]:
    """Uploads in a range of days, newest first, and whether that was all of them."""
    torrents: list[MamTorrent] = []
    seen: set[str] = set()
    offset = 0
    for _ in range(pages):
        def call(provider: MamProvider, offset: int = offset) -> Awaitable[MamPage]:
            return provider.search("", start_date=start_date, end_date=end_date, newest_first=True, offset=offset)

        try:
            page = await _request(conn, base, "recent", call, transport, sleep)
        except (MamUnavailable, ProviderError) as exc:
            result.failed += isinstance(exc, ProviderError)
            result.stopped_early = str(exc)[:300]
            return torrents, False
        result.searched += 1
        if page.ids and seen.issuperset(page.ids):
            result.stopped_early = "the site sent the same page again"
            return torrents, False
        seen.update(page.ids)
        torrents += page.torrents
        offset += page.returned
        more = offset < page.total if page.total is not None else page.returned >= PAGE_SIZE
        if not page.returned or not more:
            return torrents, True
    return torrents, False


def _resume_before(seen: list[MamTorrent], end_date: str) -> str:
    """The end date for the next look at a range that was cut off: the day after the oldest upload
    seen, so that day is read again. A single day that fills a whole look is skipped after that."""
    added = min((t.added[:10] for t in seen if t.added), default="")
    if not added:
        return end_date
    after = (datetime.strptime(added, "%Y-%m-%d") + timedelta(days=1)).strftime("%Y-%m-%d")
    return added if after == end_date else after


async def scan_recent(db_path: str | Path, base: Settings, transport: httpx.AsyncBaseTransport | None = None,
                      sleep: SleepFn = asyncio.sleep) -> MamResult:
    """The daily look at audiobooks uploaded since the last one, matched against the missing books."""
    result = MamResult()
    async with open_db(db_path) as conn:
        cfg = await effective_settings(conn, base)
        if not cfg.mam_configured:
            result.skipped = "MAM_ID is not set"
            return result
        started = _now()
        state = await _state(conn)
        if state.get("off_at"):
            result.skipped = "off after repeated errors"
            return result
        last = state.get("last_recent_scan")
        # An hour of overlap for uploads still being indexed; startDate is a whole day anyway.
        since = _parse(last) - timedelta(hours=1) if last else started - timedelta(days=RECENT_FIRST_DAYS)
        windows = [(max(since, started - timedelta(days=RECENT_MAX_DAYS)).strftime("%Y-%m-%d"), "")]
        if state.get("backlog_start"):  # what an earlier, truncated look didn't reach
            windows.append((state["backlog_start"], state["backlog_end"]))
        torrents: list[MamTorrent] = []
        left: list[tuple[str, str]] = []
        for start_date, end_date in windows:
            seen, complete = await _read_uploads(conn, base, start_date, end_date, RECENT_MAX_PAGES - result.searched,
                                                 result, transport, sleep)
            torrents += seen
            if result.stopped_early is not None:
                break
            if not complete:
                left.append((start_date, _resume_before(seen, end_date)))
        result.truncated = bool(left)
        result.uploads_seen = len({t.id for t in torrents})
        if result.stopped_early is not None and not result.failed:  # a failed request is logged already
            async with get_write_lock():
                await _log_error(conn, "recent", f"new uploads not fully read: {result.stopped_early}")
                await conn.commit()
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
                if await _book_exists(conn, book_id):
                    await _add_hits(conn, book_id, hits)
            if result.stopped_early is None:  # otherwise tomorrow's look starts from the same day again
                left = [(a, b) for a, b in left if not b or b > a]
                await _set_state(conn, last_recent_scan=_fmt(started),
                                 backlog_start=min(a for a, _ in left) if left else None,
                                 backlog_end=max(b for _, b in left) if left else None)
            await conn.commit()
        result.found = len(matched)
        result.found_titles = [titles[b] for b in matched][:20]
    return result


async def _add_hits(conn: aiosqlite.Connection, book_id: str, hits: list[tuple[Release, float]]) -> None:
    """Add uploads to a book's stored matches, keeping the ones its own search found. A book never
    searched gets a check without a query, so it stays due for its own search."""
    for rel, score in hits:
        await conn.execute(
            """INSERT OR REPLACE INTO availability_hits (book_id, source, guid, title, indexer, size_bytes, publish_date, grabs, score, info_url)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            (book_id, MAM, rel.guid, rel.title, UPLOAD, rel.size_bytes, rel.publish_date, rel.grabs, score, rel.info_url))
    await conn.execute(
        """INSERT INTO availability_checks (book_id, source, checked_at, query, status, result_count, match_count)
           VALUES (?1, ?2, ?3, NULL, 'found', ?4, ?4)
           ON CONFLICT(book_id, source) DO UPDATE SET
               query = CASE WHEN status = 'error' THEN NULL ELSE query END,  -- a failed search stays due
               status = 'found', error = NULL,
               match_count = (SELECT count(*) FROM availability_hits WHERE book_id = ?1 AND source = ?2)""",
        (book_id, MAM, _fmt(_now()), len(hits)))


# -- status -------------------------------------------------------------------------------------


async def mam_status(conn: aiosqlite.Connection, cfg: Settings) -> dict[str, Any]:
    cursor = await conn.execute(
        """SELECT count(*) AS wanted, sum(c.query IS NOT NULL) AS checked, sum(c.match_count > 0) AS found
           FROM v_missing_books m LEFT JOIN availability_checks c ON c.book_id = m.id AND c.source = ?
           WHERE m.release_status = 'released'""", (MAM,))
    row = await cursor.fetchone()
    await cursor.close()
    state = await _state(conn)
    return {"configured": cfg.mam_configured, "wanted": row["wanted"] or 0, "checked": row["checked"] or 0,
            "found": row["found"] or 0, "pass_days": cfg.MAM_PASS_DAYS,
            "searches_today": await _count_since(conn, _now() - timedelta(days=1)),
            "daily_limit": cfg.MAM_SEARCHES_PER_DAY, "last_recent_scan": state.get("last_recent_scan"),
            "paused": _pause(state, cfg.MAM_ID),
            "off": {"since": state["off_at"], "reason": state.get("off_reason", "")} if state.get("off_at") else None}


async def mam_health(conn: aiosqlite.Connection, cfg: Settings) -> HealthResult | None:
    """Health from the last real answer. Probing the site every few hours would only add load."""
    if not cfg.mam_configured:
        return None
    state = await _state(conn)
    if state.get("off_at"):
        return HealthResult(MamProvider.name, "broken", None, True, f"turned off: {state.get('off_reason')}")
    error = state.get("last_error")
    if error:
        status = "broken" if state.get("last_error_kind") == "auth" else "degraded"
        return HealthResult(MamProvider.name, status, None, True, error)
    return HealthResult(MamProvider.name, "healthy", 200) if state.get("last_ok_at") else None
