"""Where a wanted book can be found (Phase 2, December 21, 2026).

Usenet, Justin's picks:

* searched through Prowlarr's Usenet indexers, audiobook category only;
* a nightly sweep (``usenet_sweep``, 03:05 Pacific) and an on-demand check from a book;
* only Audiobookshelf admins can send a release to SABnzbd.

Indexers cap API calls per day, so the sweep searches at most USENET_SWEEP_PER_NIGHT books a night,
spaced out: books never checked first, then the oldest checks, and none checked in the last
USENET_RECHECK_DAYS. A check stores the releases that match the book in ``availability_hits``; the
Missing list shows an "On Usenet" badge for books with at least one.

The tables carry a ``source`` column: MyAnonamouse is the second source (backend/mam.py, link only,
no send) and shares the matching and storage here.
"""

from __future__ import annotations

import asyncio
import logging
import re
import uuid
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import aiosqlite
import httpx

from backend.config import Settings
from backend.db import get_write_lock, open_db
from backend.normalize import normalize_text
from backend.providers.base import ProviderError
from backend.providers.prowlarr import ProwlarrProvider, Release
from backend.providers.sabnzbd import NoAnswer, SABnzbdClient

logger = logging.getLogger(__name__)

USENET = "usenet"
# Bump when the matching rules change: Usenet books checked by older rules are searched
# again on the next sweep. 1: author initials, translations, cut-short releases, real subtitles,
# numbers with zeros, "Book N" (December 27, 2026).
RULES_VERSION = 2  # 2: raw file posts and tiny releases left out (December 27, 2026)
# The last version that could find MORE than the one before. A "none" is searched again only if older
# than this (a stricter rule can't turn it into a find); a "found" is searched again after any bump.
WIDENED_RULES_VERSION = 1
# Even a low-bitrate audiobook is about 0.2 MB a minute (~28 kbps); well below that, a release is a
# sample, one part, or an ebook, not the whole book ("An Echo in the Bone" at 74 MB for ~45 hours).
MIN_MB_PER_MINUTE = 0.12
INCOMPLETE_PENALTY = 0.3
# Smaller than any whole audiobook (a 1-hour novella at 32 kbps is ~14 MB): a single track or a
# par2/nzb file post ("Voyager": thirteen 10 MB MP3 tracks, 2026-12-27).
MIN_RELEASE_BYTES = 20_000_000
# A raw Usenet subject for one file of a post, not a release: yEnc, or a quoted file name
# ('Diana Gabaldon (Outlander 07)"An Echo in the Bone.par2"').
_FILE_POST = re.compile(r'\byenc\b|"[^"]*\.(?:par2|nzb|mp3|m4a|m4b|aac|flac|rar|zip|7z|r\d\d|\d{3})"', re.IGNORECASE)
# Running-sweep marker in the data folder; scripts/auto-deploy.sh waits while it is fresh.
SWEEP_MARKER = "usenet-sweep.running"
SWEEP_SPACING_SECONDS = 15.0  # between two sweep searches: light on Prowlarr and the indexers
SWEEP_MAX_CONSECUTIVE_ERRORS = 3  # Prowlarr down or the indexers at their limit: stop for tonight
MAX_HITS_KEPT = 15

_STOPWORDS = frozenset({"a", "an", "the", "of", "and", "to", "in", "on", "for", "at", "by", "with", "or"})
_EBOOK = frozenset({"epub", "mobi", "azw", "azw3", "pdf", "ebook", "kindle", "cbz", "cbr"})
_AUDIO = frozenset({"m4b", "mp3", "audiobook", "aac", "flac", "unabridged", "audio"})
_DRAMATIZED = frozenset({"graphicaudio", "dramatized", "dramatised", "full cast", "fullcast"})
_ABRIDGED = re.compile(r"\babridged\b")
# Translated editions: the library wants the English audiobook. These words only ever mark one.
_FOREIGN = frozenset({"ungekurzt", "ungekuerzt", "gekurzt", "gekuerzt", "horbuch", "hoerbuch", "deutsch",
                      "francais", "espanol", "castellano", "audiolibro", "italiano", "nederlands",
                      "luisterboek", "lektor"})
# Language names that are also surnames ("read by Dawn French", "Tana French"): a translation only in
# brackets ("[German]") or right before "edition", "version" or "audiobook" ("German Edition"). Not
# as the last word: release names often end with the narrator.
_LANGUAGE_NAMES = frozenset({"german", "french", "dutch", "polish", "spanish", "italian"})
_BRACKETED = re.compile(r"[\(\[\{]([^\)\]\}]*)[\)\]\}]")
_LANGUAGE_EDITION = re.compile(r"\b(german|french|dutch|polish|spanish|italian)\s+(?:edition|version|audiobook|audio)\b")
_NUMBER = re.compile(r"\d+")
_UNITS = frozenset({"kbps", "kbit", "kbits", "kb", "k", "khz", "hz", "mb", "gb", "bit", "bits", "ch"})
_VOLUME_WORDS = frozenset({"book", "volume", "vol"})
# An explicit position in a release name: "book 5", "volume 05", "vol 5", "part 2".
_POSITION = re.compile(r"\b(?:book|volume|vol|part)\s+0*(\d{1,3})\b")
# A split release: "(Part 2 of 2)", "(2 of 3)" in a book title; "Part 2", "2 of 3" in a release name.
_BOOK_PART = re.compile(r"[\(\[]\s*(?:part\s+)?(\d+)\s+of\s+(\d+)\s*[\)\]]", re.IGNORECASE)
_REL_PART = re.compile(r"\bpart\s+0*(\d+)\b|\b0*(\d+)\s+of\s+0*\d+\b")
_sending: set[tuple[str, str]] = set()  # (book_id, guid) being sent right now


def _utc_now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S")


def _tokens(text: str | None) -> list[str]:
    # "Memory's" and "Memorys" (how release names often write it) both become "memorys".
    return normalize_text((text or "").replace("'", "").replace("\u2019", "")).split()


_SERIES_NOTE = re.compile(r"\b(book|books|volume|vol|part|episode|series|novel|saga|chronicles|trilogy|litrpg)\b")
# A subtitle that is a tagline or an edition note, never the book's own title.
_TAGLINE = re.compile(r"^(a|an)\b|\b(book|books|volume|volumes|vol|part|litrpg|gamelit|progression|fantasy|adventure|"
                      r"novel|edition|pack|collection|omnibus|box set|boxed set|unabridged|dramatized|dramatised|series|complete)\b")


def main_title(title: str, series_title: str | None = None) -> str:
    """The title without a subtitle or a trailing edition note, for the search and the match.

    Trailing bracket notes go ("(Part 2 of 2) (Dramatized Adaptation)"; score_release reads the part
    from the full title). For "Head: Subtitle":

    * the subtitle alone when the head is the series ("Roverpowered, Book 1: Ruff Start", "Mana Mirror:
      The First Gate") and the subtitle is not a tagline ("A LitRPG Adventure", "Volume 1");
    * the subtitle alone too when the head is part of the series name ("Star Wars: Heir to the Empire"
      in "Star Wars: Legends");
    * the head alone when the subtitle is a series note ("Unsouled: Cradle, Book 1" becomes "Unsouled")
      or a tagline ("Crex: A Sci-fi Alien Abduction Romance" becomes "Crex"), since release names
      often leave those out;
    * otherwise both: "Magician: Apprentice" keeps its subtitle, so it can't match "Magician: Master",
      and "Star Wars: Heir to the Empire" can't match "Star Wars - Dark Force Rising"."""
    text = title or ""
    while True:  # every trailing note: "Year One (2 of 3) [Dramatized Adaptation]" -> "Year One"
        trimmed = re.sub(r"\s*[\(\[][^\)\]]*[\)\]]\s*$", "", text).strip()
        if trimmed == text or not trimmed:
            break
        text = trimmed
    head, sep, sub = text.partition(":")
    if not sep:
        return text.strip()
    sub_norm = normalize_text(sub)
    series_norm = normalize_text(series_title)
    head_norm = normalize_text(head)
    if sub_norm and not _TAGLINE.search(sub_norm) and (
            _POSITION.search(head_norm) or (series_norm and head_norm == series_norm)
            or (series_norm and f" {head_norm} " in f" {series_norm} " and len(_significant(head)) >= 2)):
        # "Roverpowered, Book 1: Ruff Start" or "Mana Mirror: The First Gate": the head is the series
        # (with its number), the subtitle is the title. Not for "The Primal Hunter 9: A LitRPG
        # Adventure" or "Heretical Oaths: Volume 1", where the subtitle is a tagline.
        return sub.strip()
    if _SERIES_NOTE.search(sub_norm) or _TAGLINE.search(sub_norm) or (series_norm and series_norm in sub_norm):
        return head.strip()
    # A real subtitle stays, however long the head: "Star Wars: Heir to the Empire" must not become
    # "Star Wars", which every Star Wars book's release matches (found in review, 2026-12-27).
    return text.strip()


def subtitle_position(title: str) -> int | None:
    """N from a "Book N" / "Volume N" subtitle that main_title drops ("Threads of Destiny: Volume 6")."""
    _, sep, sub = (title or "").partition(":")
    found = _POSITION.findall(normalize_text(sub)) if sep else []
    return int(found[0]) if found else None


def _significant(text: str) -> list[str]:
    return [t for t in _tokens(text) if t not in _STOPWORDS]


def author_key(author_name: str | None) -> str:
    """The author's surname as it appears in release names ("Wight" for "Will Wight")."""
    toks = [t for t in _tokens(author_name) if len(t) > 1 and t not in ("jr", "sr", "ii", "iii")]
    return toks[-1] if toks else ""


def _is_translation(release_title: str, rel_tokens: list[str], book_words: set[str]) -> bool:
    """A release of another language: "Ungekuerzt", "Hoerbuch", or a language name in brackets or as
    "German Edition" ("King of Envy [German]"). Words of the book's own title, series or author don't
    count."""
    if (set(rel_tokens) & _FOREIGN) - book_words:
        return True
    marked = {t for inner in _BRACKETED.findall(release_title) for t in _tokens(inner)}
    marked |= set(_LANGUAGE_EDITION.findall(" ".join(rel_tokens)))
    return bool((marked & _LANGUAGE_NAMES) - book_words)


def _author_named(author_name: str | None, surname: str, rel_tokens: list[str], book_words: set[str]) -> bool:
    """Whether the release names this author, not just someone with the same surname.

    "John.Grisham-The.Reckoning.Michael.Beck" has "Beck" from the narrator, Michael Beck, not the
    author J. L. Beck. So when a name stands right before the surname, its first letter must be one
    of the author's initials; nothing before it ("Beck - Title") or a title word is fine."""
    initials = {t[0] for t in _tokens(author_name)[:-1] if t not in ("jr", "sr", "ii", "iii", "dr")}
    for i, tok in enumerate(rel_tokens):
        if tok != surname:
            continue
        prev = rel_tokens[i - 1] if i else ""
        if (not initials or not prev or prev.isdigit() or prev in _STOPWORDS or prev in book_words
                or prev in _AUDIO or prev in _EBOOK or prev[0] in initials):  # "[Audiobook] Sanderson"
            return True
    return False


def build_query(title: str, author_name: str | None, series_title: str | None = None) -> str:
    """Surname plus main title: short queries match more release names than full ones."""
    parts = [author_key(author_name), " ".join(_tokens(main_title(title, series_title)))]
    return " ".join(p for p in parts if p).strip()


def fallback_query(title: str, series_title: str | None) -> str | None:
    """Series plus main title, for release names without the author ("The.Wandering.Inn.Book.19-
    Couriers.Outbound"). None when it would repeat the title (a book named after its series)."""
    series = " ".join(_tokens(series_title))
    main = " ".join(_tokens(main_title(title, series_title)))
    if not series or not main or series in main or main in series:
        return None
    return f"{series} {main}"


@dataclass
class BookRef:
    id: str
    title: str
    author_name: str | None
    series_title: str | None = None
    edition_type: str = "standard"
    sequence: float | None = None  # position in the series it is wanted in
    runtime_minutes: int | None = None  # the book's length, for spotting cut-short releases


def score_release(book: BookRef, release_title: str) -> float | None:
    """How well a release name matches the book, or None when it doesn't.

    Every significant word of the main title must be there, with the same numbers ("Volume 2" never
    matches "Volume 3"), and the author's surname or the series name too. Ebooks, abridged
    releases, and dramatized releases for a standard book are left out."""
    rel_tokens = _tokens(release_title)
    # "64 kbps", "44 khz", "320 MB": a number with a unit is no book number.
    unit_numbers = {i for i, t in enumerate(rel_tokens[:-1]) if t.isdigit() and rel_tokens[i + 1] in _UNITS}
    # Numbers compare without leading zeros: "The Primal Hunter 09" is "The Primal Hunter 9".
    rel = {t.lstrip("0") or "0" if t.isdigit() else t for t in rel_tokens}
    rel_text = " ".join(rel_tokens)
    if rel & _EBOOK and not rel & _AUDIO:
        return None
    if _ABRIDGED.search(rel_text) and "unabridged" not in rel:
        return None
    title_words = _significant(main_title(book.title, book.series_title)) or _tokens(book.title)
    # "Carl's" normalizes to "carl s"; a lone letter is noise that release names often drop.
    title_words = [w for w in title_words if len(w) > 1 or w.isdigit()] or title_words
    # "He Who Fights with Monsters, Book 2": releases often write just "2".
    title_words = [w for i, w in enumerate(title_words)
                   if not (w in _VOLUME_WORDS and i + 1 < len(title_words) and title_words[i + 1].isdigit())]
    title_words = [w.lstrip("0") or "0" if w.isdigit() else w for w in title_words]
    if not title_words or not all(w in rel for w in title_words):
        return None
    if _is_translation(release_title, rel_tokens, set(title_words) | set(_tokens(book.series_title))
                       | set(_tokens(book.author_name))):
        return None
    title_numbers = set(_NUMBER.findall(" ".join(title_words)))
    # Whole-number words only: "m4b" and "64kbps" are not book numbers.
    rel_numbers = {t.lstrip("0") or "0" for i, t in enumerate(rel_tokens) if t.isdigit() and i not in unit_numbers}
    if title_numbers and not {n.lstrip("0") or "0" for n in title_numbers} <= rel_numbers:
        return None
    part = _BOOK_PART.search(book.title or "")
    rel_parts = {a or b for a, b in _REL_PART.findall(rel_text)}
    part_penalty = 0.0
    if part:
        # One part of a split dramatized release: the part number decides, not the series number.
        if rel_parts and part.group(1).lstrip("0") not in {p.lstrip("0") for p in rel_parts}:
            return None
        if not rel_parts:
            part_penalty = 0.1  # probably the whole book, which also covers this part
    sub_pos = subtitle_position(book.title) if not (title_numbers or part) else None
    position = sub_pos if sub_pos is not None else (
        int(book.sequence) if not part and book.sequence is not None and book.sequence == int(book.sequence)
        else None)
    if position is not None:
        seq = str(position)
        marked = {m.lstrip("0") or "0" for m in _POSITION.findall(rel_text)}
        if marked and seq not in marked and not title_numbers:
            return None  # "Book 5" in the name, and this is book 2
        series_set = set(_significant(book.series_title or ""))
        named_after_series = bool(series_set) and set(title_words) <= series_set
        # A dropped "Volume 6" subtitle means the rest of the title is shared by every volume.
        if (named_after_series or sub_pos is not None) and not title_numbers:
            # The book is named after its series ("Dungeon Crawler Carl", book 1): every later
            # book's release has those words too, so the number in the name must be this one's.
            small = {n for n in rel_numbers if len(n) <= 2}
            if small and seq not in small:
                return None
    surname = author_key(book.author_name)
    series_words = _significant(book.series_title or "")
    has_author = bool(surname) and _author_named(book.author_name, surname, rel_tokens,
                                                 set(title_words) | set(series_words))
    has_series = bool(series_words) and all(w in rel for w in series_words)
    if not (has_author or has_series):
        return None
    dramatized = bool(rel & _DRAMATIZED) or "full cast" in rel_text or "graphic audio" in rel_text
    if book.edition_type == "standard" and dramatized:
        return None
    score = 0.5
    score += 0.3 if has_author else 0.0
    score += 0.1 if has_series else 0.0
    score += 0.05 if rel & _AUDIO else 0.0
    if book.edition_type == "dramatized" and dramatized:
        score += 0.05
    # A name that is mostly the book's own words is a cleaner match than one with lots extra.
    extra = len([t for t in rel_tokens if t not in set(title_words) | set(series_words) | {surname}])
    score -= min(0.1, extra * 0.005) + part_penalty
    return round(score, 3)


def filed_as_audio(release: Release) -> bool:
    """Whether a release may be an audiobook going by its category and name.

    A release filed under Audio (Newznab 3000-3999), or with no category, goes on to the match. One
    filed elsewhere, such as Books (7000), counts only when its name says it is audio ("m4b",
    "audiobook", "unabridged"...), so a plain ebook named "Author - Title" is never offered."""
    standard = [c for c in release.categories if c < 100000]  # 100000+ are indexer-specific ids
    if not standard or any(3000 <= c < 4000 for c in standard):
        return True
    return bool(set(_tokens(release.title)) & _AUDIO)


def whole_release(release: Release) -> bool:
    """False for one file of a post (a track, a par2) rather than the whole book."""
    if release.size_bytes is not None and 0 < release.size_bytes < MIN_RELEASE_BYTES:
        return False
    return not _FILE_POST.search(release.title or "")


def looks_incomplete(size_bytes: int | None, runtime_minutes: int | None) -> bool:
    """A release far too small for the book's length (both known)."""
    if not size_bytes or not runtime_minutes:
        return False
    return size_bytes / 1_000_000 / runtime_minutes < MIN_MB_PER_MINUTE


def match_releases(book: BookRef, releases: list[Release]) -> list[tuple[Release, float]]:
    """Matching releases, best first (score, then most grabbed, then newest)."""
    seen: set[str] = set()
    out: list[tuple[Release, float]] = []
    for rel in releases:
        if rel.guid in seen:
            continue
        seen.add(rel.guid)
        if not filed_as_audio(rel) or not whole_release(rel):
            continue
        score = score_release(book, rel.title)
        if score is not None:
            if looks_incomplete(rel.size_bytes, book.runtime_minutes):
                score = round(score - INCOMPLETE_PENALTY, 3)  # still listed, but last
            out.append((rel, score))
    out.sort(key=lambda pair: str(pair[0].publish_date or ""), reverse=True)  # newest first among equals
    out.sort(key=lambda pair: (-pair[1], -(pair[0].grabs or 0)))  # stable: keeps that order
    return out[:MAX_HITS_KEPT]


# -- storage ------------------------------------------------------------------------------------


async def _book_ref(conn: aiosqlite.Connection, book_id: str) -> BookRef | None:
    cursor = await conn.execute(
        """SELECT b.id, b.title, b.edition_type, a.name AS author_name, w.series_title AS wanted_series,
                  s.title AS main_series, w.effective_sequence, COALESCE(b.manual_sequence, b.sequence_num) AS own_sequence,
                  b.runtime_minutes
           FROM books b LEFT JOIN v_missing_books w ON w.id = b.id JOIN authors a ON a.id = b.author_id LEFT JOIN series s ON s.id = b.series_id
           WHERE b.id = ?""", (book_id,))
    row = await cursor.fetchone()
    await cursor.close()
    if row is None:
        return None
    wanted = row["wanted_series"] is not None
    return BookRef(row["id"], row["title"], row["author_name"],
                   row["wanted_series"] if wanted else row["main_series"], row["edition_type"],
                   row["effective_sequence"] if wanted else row["own_sequence"], row["runtime_minutes"])


async def record_check(conn: aiosqlite.Connection, book_id: str, source: str, query: str,
                       result_count: int, hits: list[tuple[Release, float]], error: str | None) -> bool:
    """Replace the book's stored check and hits for ``source``. Caller holds the write lock and commits.

    A failed search keeps the previous hits: an indexer outage shouldn't hide a book that was found.
    Returns False, storing nothing, when the book is gone (a sync removed it during a long sweep)."""
    cursor = await conn.execute("SELECT 1 FROM books WHERE id = ?", (book_id,))
    exists = await cursor.fetchone() is not None
    await cursor.close()
    if not exists:
        return False
    status = "error" if error else ("found" if hits else "none")
    if not error:
        await conn.execute("DELETE FROM availability_hits WHERE book_id = ? AND source = ?", (book_id, source))
        for rel, score in hits:
            await conn.execute(
                """INSERT OR REPLACE INTO availability_hits
                   (book_id, source, guid, title, indexer, indexer_id, size_bytes, publish_date, grabs, score,
                    info_url, download_url)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                (book_id, source, rel.guid, rel.title, rel.indexer, rel.indexer_id, rel.size_bytes,
                 rel.publish_date, rel.grabs, score, rel.info_url, rel.download_url))
    match_count = len(hits)
    if error:
        cursor = await conn.execute("SELECT count(*) FROM availability_hits WHERE book_id = ? AND source = ?",
                                    (book_id, source))
        match_count = (await cursor.fetchone())[0]
        await cursor.close()
    await conn.execute(
        """INSERT INTO availability_checks (book_id, source, checked_at, query, status, result_count, match_count, error,
                                            rules_version)
           VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
           ON CONFLICT(book_id, source) DO UPDATE SET checked_at = excluded.checked_at, query = excluded.query,
               status = excluded.status, result_count = excluded.result_count,
               match_count = excluded.match_count, error = excluded.error, rules_version = excluded.rules_version""",
        (book_id, source, _utc_now(), query, status, result_count, match_count, (error or None) and error[:500],
         RULES_VERSION))
    return True


def _prowlarr(cfg: Settings, transport: httpx.AsyncBaseTransport | None, **kwargs: Any) -> ProwlarrProvider:
    return ProwlarrProvider(cfg.PROWLARR_URL, cfg.PROWLARR_API_KEY, cfg.prowlarr_categories_list,
                            transport=transport, **kwargs)


async def _search_one(provider: ProwlarrProvider, book: BookRef) -> tuple[str, int, list[tuple[Release, float]], str | None]:
    query = build_query(book.title, book.author_name, book.series_title)
    try:
        releases = await provider.search(query)
        if not any(filed_as_audio(r) for r in releases):
            # One more search only when the first found nothing that could be an audiobook (indexers
            # cap calls a day). Books (7000) is searched too, so an ebook alone counts as nothing.
            second = fallback_query(book.title, book.series_title)
            if second:
                query = f"{query} | {second}"
                releases = await provider.search(second)
    except ProviderError as exc:
        return query, 0, [], str(exc)
    return query, len(releases), match_releases(book, releases), None


async def search_usenet(conn: aiosqlite.Connection, cfg: Settings, book_id: str,
                        transport: httpx.AsyncBaseTransport | None = None) -> dict[str, Any]:
    """Search one book now (the on-demand check) and store the result."""
    book = await _book_ref(conn, book_id)
    if book is None:
        raise LookupError("book not found")
    # No retry and a shorter timeout: someone is waiting, the check can make two searches, and
    # Cloudflare gives up on a request after 100 seconds.
    provider = _prowlarr(cfg, transport, max_retries=0, timeout=40.0)
    try:
        query, count, hits, error = await _search_one(provider, book)
    finally:
        await provider.aclose()
    async with get_write_lock():
        await record_check(conn, book_id, USENET, query, count, hits, error)
        await conn.commit()
    return await availability_for(conn, book_id)


async def availability_for(conn: aiosqlite.Connection, book_id: str) -> dict[str, Any]:
    """Stored checks, hits and sends for one book, every source. No download URLs (internal)."""
    cursor = await conn.execute("SELECT * FROM availability_checks WHERE book_id = ?", (book_id,))
    checks = {r["source"]: {k: r[k] for k in ("checked_at", "query", "status", "result_count", "match_count", "error")}
              for r in await cursor.fetchall()}
    await cursor.close()
    cursor = await conn.execute(
        """SELECT h.source, h.guid, h.title, h.indexer, h.size_bytes, h.publish_date, h.grabs, h.score, h.info_url,
                  b.runtime_minutes
           FROM availability_hits h JOIN books b ON b.id = h.book_id
           WHERE h.book_id = ? ORDER BY h.score DESC, h.grabs DESC""", (book_id,))
    hits = []
    for r in await cursor.fetchall():
        hit = dict(r)
        hit["looks_incomplete"] = looks_incomplete(hit["size_bytes"], hit.pop("runtime_minutes"))
        hits.append(hit)
    await cursor.close()
    cursor = await conn.execute(
        """SELECT id, source, guid, title, client, sent_by, sent_at, status, error
           FROM availability_sends WHERE book_id = ? ORDER BY sent_at DESC LIMIT 10""", (book_id,))
    sends = [dict(r) for r in await cursor.fetchall()]
    await cursor.close()
    return {"book_id": book_id, "checks": checks, "hits": hits, "sends": sends}


class SendError(RuntimeError):
    """A send that failed in a way the person should see (no secrets in the message)."""


class AlreadySent(RuntimeError):
    """The same release was sent for this book in the last day."""


async def send_to_sabnzbd(conn: aiosqlite.Connection, cfg: Settings, book_id: str, guid: str, sent_by: str,
                          transport: httpx.AsyncBaseTransport | None = None) -> dict[str, Any]:
    """Fetch the release's NZB through Prowlarr and queue it in SABnzbd's audiobooks category.

    Records the send (sent or failed). On success a missing book is marked Acquiring, so it leaves
    the Missing list while the download reaches Audiobookshelf."""
    cursor = await conn.execute(
        """SELECT h.*, b.title AS book_title, b.ownership_status AS book_status, b.asin AS book_asin, a.name AS author_name
           FROM availability_hits h JOIN books b ON b.id = h.book_id JOIN authors a ON a.id = b.author_id
           WHERE h.book_id = ? AND h.source = ? AND h.guid = ?""", (book_id, USENET, guid))
    hit = await cursor.fetchone()
    await cursor.close()
    if hit is None:
        raise LookupError("that release is no longer listed for this book; check again")
    if hit["book_status"] in ("owned", "owned_via_omnibus"):
        raise AlreadySent("this book is already in the library")
    if not hit["download_url"]:
        raise SendError("this release has no download link")
    key = (book_id, guid)
    if key in _sending:
        raise AlreadySent("this release is being sent right now")
    _sending.add(key)
    try:
        return await _send(conn, cfg, hit, book_id, guid, sent_by, transport)
    finally:
        _sending.discard(key)


async def _send(conn: aiosqlite.Connection, cfg: Settings, hit: Any, book_id: str, guid: str, sent_by: str,
                transport: httpx.AsyncBaseTransport | None) -> dict[str, Any]:
    cursor = await conn.execute(
        "SELECT sent_by, sent_at FROM availability_sends WHERE book_id = ? AND guid = ? AND status = 'sent' "
        "AND sent_at >= datetime('now', '-1 day')", (book_id, guid))
    earlier = await cursor.fetchone()
    await cursor.close()
    if earlier is not None:  # a double click, or two admins at once: SABnzbd would download it twice
        raise AlreadySent(f"{earlier['sent_by']} already sent this release at {earlier['sent_at']} UTC")
    # Someone is waiting behind Cloudflare's 100-second limit: no retry, 30 s for the NZB, 40 s for
    # SABnzbd (longer, because a slow answer there may still mean the job was queued).
    prowlarr = _prowlarr(cfg, transport, max_retries=0, timeout=30.0)
    sab = SABnzbdClient(cfg.SABNZBD_URL, cfg.SABNZBD_API_KEY, cfg.SABNZBD_CATEGORY, transport=transport,
                        timeout=40.0)
    job_id: str | None = None
    error: str | None = None
    uncertain: str | None = None
    # A whole-book release for one part of a split edition ("Fourth Wing (Part 2 of 2)"): that part's
    # ASIN would make the organizer file the whole book as Part 2, so leave it out.
    whole_for_part = _BOOK_PART.search(hit["book_title"] or "") and not _REL_PART.findall(
        " ".join(_tokens(hit["title"])))
    try:
        nzb = await prowlarr.fetch_nzb(hit["download_url"])
        job_id = await sab.add_nzb(nzb, f"{hit['author_name']} - {hit['book_title']}",
                                   None if whole_for_part else hit["book_asin"])
    except NoAnswer as exc:
        # The upload went out but SABnzbd didn't answer: it may well be queued. Count it as sent, so a
        # second press can't download it twice, and say to look in SABnzbd.
        uncertain = f"{exc}; it may still be queued, so look in SABnzbd before sending again"
    except ProviderError as exc:
        error = str(exc)
    finally:
        await prowlarr.aclose()
        await sab.aclose()
    send_id = str(uuid.uuid4())
    async with get_write_lock():
        await conn.execute(
            """INSERT INTO availability_sends (id, book_id, source, guid, title, client, client_job_id, sent_by,
                                               sent_at, status, error)
               VALUES (?, ?, ?, ?, ?, 'sabnzbd', ?, ?, ?, ?, ?)""",
            (send_id, book_id, USENET, guid, hit["title"], job_id, sent_by, _utc_now(),
             "failed" if error else "sent", (error or uncertain or None) and (error or uncertain)[:500]))
        marked = False
        if not error:
            cursor = await conn.execute(
                "UPDATE books SET ownership_status = 'pending_ingest', pending_ingest_at = ? "
                "WHERE id = ? AND ownership_status = 'missing'", (_utc_now(), book_id))
            marked = cursor.rowcount == 1
            await cursor.close()
        await conn.commit()
    if error:
        raise SendError(error)
    return {"id": send_id, "book_id": book_id, "client_job_id": job_id, "marked_acquiring": marked,
            "category": cfg.SABNZBD_CATEGORY, "warning": uncertain}


# -- nightly sweep ------------------------------------------------------------------------------


@dataclass
class SweepResult:
    searched: int = 0
    found: int = 0
    errors: int = 0
    stopped_early: str | None = None
    skipped: str | None = None
    found_titles: list[str] = field(default_factory=list)


async def sweep_candidates(conn: aiosqlite.Connection, source: str, recheck_days: int, limit: int,
                           failed_after_days: int = 0, rules_version: int | None = None) -> list[BookRef]:
    """Released wanted books: never searched first, then ones whose last search failed (an outage
    shouldn't push a book back a week), then the oldest check; none checked recently.

    A check without a query is a match that came from elsewhere (MyAnonamouse's new uploads), so the
    book itself still counts as never searched. With ``rules_version``, a find made by older matching
    rules, or a "none" from before WIDENED_RULES_VERSION, is due too: an old find before anything else, an old "none" right after the failed ones (Usenet only: MyAnonamouse has a daily request cap)."""
    # A "found" from older rules may be a wrong match (The Reckoning), so it is due too; a found with no
    # query came from MyAnonamouse's upload scan, not from a search, and is handled above.
    stale = ("((c.status = 'none' AND c.rules_version < ?) OR (c.status = 'found' AND c.query IS NOT NULL"
             " AND c.rules_version < ?))" if rules_version is not None else "0")
    stale_args = ((min(rules_version, WIDENED_RULES_VERSION), rules_version) if rules_version is not None else ())
    # An old-rules find goes first of all, ahead of never-searched books: it may be a wrong match that
    # someone could send, and there are only a few (15 on 2026-12-28, which had waited behind ~450 new).
    stale_found = ("(c.status = 'found' AND c.query IS NOT NULL AND c.rules_version < ?)"
                   if rules_version is not None else "0")
    stale_found_args = (rules_version,) if rules_version is not None else ()
    cursor = await conn.execute(
        f"""SELECT m.id, m.title, m.author_name, m.series_title, m.edition_type, m.effective_sequence,
                   b.runtime_minutes
            FROM v_missing_books m
            JOIN books b ON b.id = m.id
            LEFT JOIN availability_checks c ON c.book_id = m.id AND c.source = ?
            WHERE m.release_status = 'released'
              AND (c.checked_at IS NULL OR (c.query IS NULL AND c.status = 'found') OR (c.status = 'error' AND c.checked_at <= datetime('now', ?))
                   OR {stale} OR c.checked_at < datetime('now', ?))
            ORDER BY NOT {stale_found}, c.checked_at IS NOT NULL AND NOT (c.query IS NULL AND c.status = 'found'), c.status <> 'error',
                     NOT {stale}, c.checked_at, m.release_date DESC
            LIMIT ?""",
        (source, f"-{int(failed_after_days)} days",
         *stale_args, f"-{int(recheck_days)} days", *stale_found_args, *stale_args, limit))
    rows = await cursor.fetchall()
    await cursor.close()
    return [BookRef(r["id"], r["title"], r["author_name"], r["series_title"], r["edition_type"],
                    r["effective_sequence"], r["runtime_minutes"]) for r in rows]


def _write_marker(marker: Path) -> None:
    """Tell auto-deploy a sweep is running (it skips while the file is fresh); best effort."""
    try:
        marker.write_text(_utc_now() + "\n")
    except OSError:
        pass


async def sweep_usenet(db_path: str | Path, cfg: Settings, transport: httpx.AsyncBaseTransport | None = None,
                       spacing: float = SWEEP_SPACING_SECONDS, sleep: Any = asyncio.sleep) -> SweepResult:
    result = SweepResult()
    if not cfg.usenet_search_configured:
        result.skipped = "Prowlarr is not configured"
        return result
    if cfg.USENET_SWEEP_PER_NIGHT <= 0:
        result.skipped = "USENET_SWEEP_PER_NIGHT is 0"
        return result
    async with open_db(db_path) as conn:
        books = await sweep_candidates(conn, USENET, cfg.USENET_RECHECK_DAYS, cfg.USENET_SWEEP_PER_NIGHT,
                                       rules_version=RULES_VERSION)
        provider = _prowlarr(cfg, transport)
        consecutive_errors = 0
        marker = Path(db_path).parent / SWEEP_MARKER
        _write_marker(marker)
        try:
            for i, book in enumerate(books):
                if i:
                    await sleep(spacing)
                    _write_marker(marker)  # kept fresh; auto-deploy ignores one older than 30 minutes
                query, count, hits, error = await _search_one(provider, book)
                async with get_write_lock():
                    stored = await record_check(conn, book.id, USENET, query, count, hits, error)
                    await conn.commit()
                if not stored:
                    continue  # removed from the library while the sweep ran
                result.searched += 1
                if error:
                    result.errors += 1
                    consecutive_errors += 1
                    if consecutive_errors >= SWEEP_MAX_CONSECUTIVE_ERRORS:
                        result.stopped_early = error[:300]
                        break
                    continue
                consecutive_errors = 0
                if hits:
                    result.found += 1
                    result.found_titles.append(book.title)
        finally:
            marker.unlink(missing_ok=True)
            await provider.aclose()
    result.found_titles = result.found_titles[:20]
    return result


async def usenet_status(conn: aiosqlite.Connection, cfg: Settings) -> dict[str, Any]:
    """What the UI needs to show the Usenet buttons, and how far the sweep has got."""
    cursor = await conn.execute(
        """SELECT count(*) AS wanted,
                  sum(c.checked_at IS NOT NULL) AS checked,
                  sum(c.match_count > 0) AS found
           FROM v_missing_books m
           LEFT JOIN availability_checks c ON c.book_id = m.id AND c.source = ?
           WHERE m.release_status = 'released'""", (USENET,))
    row = await cursor.fetchone()
    await cursor.close()
    return {
        "search_configured": cfg.usenet_search_configured,
        "send_configured": cfg.usenet_send_configured,
        "category": cfg.SABNZBD_CATEGORY if cfg.usenet_send_configured else None,
        "sweep_per_night": cfg.USENET_SWEEP_PER_NIGHT,
        "recheck_days": cfg.USENET_RECHECK_DAYS,
        "wanted": row["wanted"] or 0,
        "checked": row["checked"] or 0,
        "found": row["found"] or 0,
    }
