"""Step C: ownership matching, dedupe, release-date capture and narrator continuity.

The catalog sync hands every upstream :class:`ProviderBook` for a series to
:func:`upsert_upstream_book`, which finds the existing ``books`` row it belongs to (or inserts one)
using the PLAN_V3 precedence:

1. ASIN, including ``alt_asins_json``;
2. ``hardcover_book_id``, then ISBN;
3. the composite ``(series_id, round(COALESCE(manual_sequence, sequence_num, -1.0), 2),
   normalized_title)`` within the same edition type;
4. title match among same-sequence, same-edition rows in the series (a ratio >= 0.88, or
   :func:`same_book_at_number`) and the author's owned books outside it;
5. otherwise a new row: ``needs_review`` when the family owns another title at that number.

:func:`settle_reviews` asks the same questions again on every sync, so a waiting row clears by
itself once the rules, or the library, can answer it.

Owned rows come from the ABS sync (``source_provider = 'abs'``), so a merge into one of them is
what marks an upstream title as owned.
"""

from __future__ import annotations

import json
import re
import sqlite3
import uuid
from dataclasses import dataclass, field
from datetime import date, datetime, timezone
from typing import Any

import aiosqlite
from rapidfuzz import fuzz

from backend.events import queue_event
from backend.normalize import normalize_text, parse_sequence
from backend.providers.editions import detect_edition_type
from backend.providers.models import ProviderBook

FUZZY_OWNED = 0.88
FUZZY_CROSS_SERIES = 0.90
TBA_YEAR = 2100

# Lower rank = more authoritative for release dates.
PROVIDER_RANK = {"audible": 0, "hardcover": 1, "apple_books": 2, "abs_community": 3, "google_books": 4, "abs": 9}

_PAREN_RE = re.compile(r"[\(\[][^\)\]]*[\)\]]")
_NOISE_RE = re.compile(
    r"\b(a novel|unabridged|abridged|dramatized adaptation|dramatised adaptation|full cast edition|"
    r"(book|volume|vol|part|arc)\s+\d+(\.\d+)?)\b"
)
# "Completionist Chronicles Series # 1, Ritualist" / "Book 1: The Final Empire" -> the real title.
_SERIES_PREFIX_RE = re.compile(
    r"^.{0,80}?\b(?:series|saga|book|volume|vol\.?)\s*#?\s*\d+(?:\.\d+)?\s*[,:\-\u2013\u2014]\s*(?P<rest>\S.*)$",
    re.IGNORECASE,
)
_ONLY_PART_RE = re.compile(r"^(?:part|pt\.?)\s*\d+\W*$", re.IGNORECASE)
_ROMAN_RE = re.compile(r"^x{0,3}(ix|iv|v?i{0,3})$")
_ROMAN_VALUES = {"i": 1, "v": 5, "x": 10}


def _roman_to_int(token: str) -> int | None:
    if len(token) < 2 or not _ROMAN_RE.match(token):
        return None
    total, prev = 0, 0
    for ch in reversed(token):
        value = _ROMAN_VALUES[ch]
        total = total - value if value < prev else total + value
        prev = max(prev, value)
    return total or None


_SERIES_SUBTITLE_RE = re.compile(r"(\b(book|volume|vol|part)\.?\s*\d+|#\s*\d+)", re.IGNORECASE)
_TITLE_NUMBER_RE = re.compile(r"\b(?:book|volume|vol)\.?\s*(\d+(?:\.\d+)?)\b", re.IGNORECASE)


def title_number(title: str | None) -> float | None:
    """'The Wandering Inn, Volume 2' -> 2.0 (for owned items ABS holds without a sequence)."""
    match = _TITLE_NUMBER_RE.search(title or "")
    return float(match.group(1)) if match else None


def strip_series_prefix(title: str) -> str:
    match = _SERIES_PREFIX_RE.match(title.strip())
    if not match or _ONLY_PART_RE.match(match.group("rest")):
        # "Eragon: The Inheritance Cycle, Book 1 - Part 2": what follows is no title.
        return title
    return match.group("rest")


def clean_title(title: str | None, keep_subtitle: bool = False) -> str:
    """Title form used for fuzzy matching: no subtitle, brackets, book-number noise or articles."""
    if not title:
        return ""
    text = strip_series_prefix(title)
    if ":" in text and not keep_subtitle:
        head = text.split(":", 1)[0]
        if normalize_text(head):
            text = head
    text = _PAREN_RE.sub(" ", text)
    text = normalize_text(text)
    text = _NOISE_RE.sub(" ", text)
    tokens = []
    for token in text.split():
        roman = _roman_to_int(token)
        tokens.append(str(roman) if roman is not None else token)
    if tokens and tokens[0] in ("the", "a", "an") and len(tokens) > 1:
        tokens = tokens[1:]
    return " ".join(tokens)


def title_ratio(a: str | None, b: str | None) -> float:
    ca, cb = clean_title(a), clean_title(b)
    if not ca or not cb:
        return 0.0
    return fuzz.token_sort_ratio(ca, cb) / 100.0


def _pair_ratio(ca: str, cb: str) -> float:
    if not ca or not cb:
        return 0.0
    # The second form catches spacing differences ("Night Hawks" / "Nighthawks").
    return max(fuzz.token_sort_ratio(ca, cb), fuzz.ratio(ca.replace(" ", ""), cb.replace(" ", ""))) / 100.0


def _has_subtitle(title: str | None) -> bool:
    return bool(title) and ":" in strip_series_prefix(title or "")


def title_forms(title: str | None, subtitle: str | None = None) -> set[str]:
    """Every reasonable reading of a title: without subtitle, with it, the part after ':', and an
    upstream subtitle field ("The Final Empire" / "Mistborn, Book 1")."""
    forms = {clean_title(title), clean_title(title, keep_subtitle=True)}
    if _has_subtitle(title):
        forms.add(clean_title(strip_series_prefix(title or "").split(":", 1)[1]))
    if subtitle and _SERIES_SUBTITLE_RE.search(subtitle):
        # Only "Mistborn, Book 1"-style subtitles name the series; a contents list ("Lord Foul's
        # Bane, The Illearth War, ...") would otherwise match one of the volumes it contains.
        forms.add(clean_title(subtitle))
    return {f for f in forms if f}


def loose_title_ratio(a: str | None, b: str | None, a_subtitle: str | None = None) -> float:
    """Best match over all title forms. Only for candidates already in the same series *and* at the
    same position, where two different titles are very unlikely to be two different books."""
    best = 0.0
    for fa in title_forms(a, a_subtitle):
        for fb in title_forms(b):
            best = max(best, _pair_ratio(fa, fb))
    return best


_NUMBER_WORDS = {
    "one": 1, "two": 2, "three": 3, "four": 4, "five": 5, "six": 6, "seven": 7, "eight": 8, "nine": 9,
    "ten": 10, "eleven": 11, "twelve": 12, "first": 1, "second": 2, "third": 3, "fourth": 4, "fifth": 5,
}


def title_numbers(title: str | None) -> frozenset[float]:
    """Every number a title carries ("Cradle Book 4", "Volume Two", "Part III"), after dropping a
    series-name prefix ("Completionist Chronicles Series # 1, Ritualist" carries none)."""
    found: set[float] = set()
    for token in normalize_text(strip_series_prefix(title or "")).split():
        if re.fullmatch(r"\d+(\.\d+)?", token):
            found.add(float(token))
        elif token in _NUMBER_WORDS:
            found.add(float(_NUMBER_WORDS[token]))
        else:
            roman = _roman_to_int(token)
            if roman is not None:
                found.add(float(roman))
    return frozenset(found)


def strict_title_ratio(a: str | None, b: str | None) -> float:
    """Title match with no series/position context (an owned book filed under another series).

    Full titles are compared, subtitle included, so "Magician: Apprentice" never matches
    "Magician: Master". Only when exactly one side has a subtitle are the main titles compared
    too ("The Churn: An Expanse Novella" / "The Churn"). Titles must carry the same numbers:
    clean_title drops "Book 4" / "Arc 2", and without a position to compare, "Cradle Book 4"
    would otherwise match an owned "Cradle Book 3"."""
    if title_numbers(a) != title_numbers(b):
        return 0.0
    score = _ordered_ratio(clean_title(a, keep_subtitle=True), clean_title(b, keep_subtitle=True))
    if _has_subtitle(a) != _has_subtitle(b):
        score = max(score, _ordered_ratio(clean_title(a), clean_title(b)))
    return score


_LEADING_NUMBER_RE = re.compile(r"^(\d+(?:\.\d+)?)(?:\s*[-.:]\s*|\s+)(?=\S)")


def names_unnumbered(owned_title: str, title: str, series_title: str, number: float) -> bool:
    """Is a library book that sits in the series without a number the listing's book at ``number``?
    ("Pawn of Prophecy" with no number is The Belgariad #1; "03 Stolen Vows" is "Stolen Vows" #3.)

    Without a number to agree on, the titles must be the same, not just alike: a wrong match hides a
    book that really is missing. Only the listing's own number may stand in one of them, and a later
    volume's number in the listing alone is not enough ("Dungeon Heart" is not "Dungeon Heart, Book 2"). A subtitle
    on one side is ignored only when it names the series ("To Summon the Familiar: Familiars of the
    Phoenix Empire, Book 1"): "Magician: Apprentice" is not the whole of "Magician". And a title that
    is just (part of) the series name says nothing about which volume it is."""
    # A number only the listing carries is fine for book 1 ("Dungeon Heart, Book 1").
    own_number_missing = number != 1 and bool(title_numbers(title) - title_numbers(owned_title))
    lead = _LEADING_NUMBER_RE.match(owned_title)
    if lead and float(lead.group(1)) == number and not _LEADING_NUMBER_RE.match(title):  # "3 Below" is a title
        owned_title = owned_title[lead.end():]
    if (title_numbers(owned_title) ^ title_numbers(title)) - {number}:
        return False

    def same(keep_subtitle: bool) -> bool:
        a, b = (clean_title(t, keep_subtitle=keep_subtitle).replace(" ", "") for t in (owned_title, title))
        return bool(a) and a == b

    if same(True):
        return not own_number_missing
    if _has_subtitle(owned_title) == _has_subtitle(title):
        return False
    if own_number_missing and _has_subtitle(owned_title):
        return False
    subtitle = normalize_text((owned_title if _has_subtitle(owned_title) else title).split(":", 1)[1])
    if normalize_text(series_title) not in subtitle:
        return False
    if set(clean_title(title).split()) <= set(clean_title(series_title, keep_subtitle=True).split()):
        return False
    return same(False)


def _ordered_ratio(ca: str, cb: str) -> float:
    """Like :func:`_pair_ratio`, but word order counts. Without a series position to go by, the
    same words in another order are another book ("Of Sea and Shadow" is Elder Empire: Sea #1,
    "Of Shadow and Sea" is Elder Empire: Shadow #1)."""
    if not ca or not cb:
        return 0.0
    return max(fuzz.ratio(ca, cb), fuzz.ratio(ca.replace(" ", ""), cb.replace(" ", ""))) / 100.0


# -- same numbered position -----------------------------------------------------------------------

_ARTICLES = {"the", "a", "an"}
_VOLUME_WORDS = {"book", "volume", "vol", "part", "no", "number"}
_SMALL_ROMAN = {"i": 1, "v": 5, "x": 10}
# "The Renegades" / "The Renegades of Pern", "Twelve Kings" / "Twelve Kings in Sharakhai".
_TAIL_LINKS = {"of", "in", "at", "from", "on", "with"}
# "The Story of Peter Pan", "Fireside Reading of Peter Pan". Not any "... of": "Children of Dune".
_RETELLING_RE = re.compile(r"^(?:\w+ )?(?:story|tale|reading|retelling) of$")


def _main_words(title: str, series_title: str) -> str:
    """The part of a title that names the book: no series-name prefix, no subtitle after ':' or
    ',', no articles. "Six Tudor Queens: Anne Boleyn, A King's Obsession" -> "anne boleyn"."""
    series_words = clean_title(series_title, keep_subtitle=True)
    text = _PAREN_RE.sub(" ", strip_series_prefix(title))
    segments = [seg for seg in text.split(":") if clean_title(seg, keep_subtitle=True)]
    named = [seg for seg in segments if clean_title(seg, keep_subtitle=True) != series_words]
    main = (named or segments or [""])[0]
    head = clean_title(main.split(",", 1)[0], keep_subtitle=True) or clean_title(main, keep_subtitle=True)
    return " ".join(w for w in head.split() if w not in _ARTICLES)


def _is_bare_volume(title: str, series_title: str, number: float) -> bool:
    """True for a title that is only the series name and this number ("Dark Tower II" at #2)."""
    words = [w for w in normalize_text(title).split() if w not in _ARTICLES]
    series_words = [w for w in normalize_text(series_title).split() if w not in _ARTICLES]
    if not series_words or words[: len(series_words)] != series_words:
        return False
    rest = [w for w in words[len(series_words):] if w not in _VOLUME_WORDS]
    if len(rest) != 1:
        return False
    word = rest[0]
    if word.isdigit():
        return float(word) == number
    value = _SMALL_ROMAN.get(word) or _roman_to_int(word) or _NUMBER_WORDS.get(word)
    return value is not None and float(value) == number


def is_series_name(title: str, series_title: str) -> bool:
    """True for a listing titled only with the series name ("First Fist" at First Fist #1). Next to
    an owned book at that number it is that book: an old edition of "Seventh Bridge to the Heavens"
    (Justin, December 24, 2026), or "The Lord of the Rings" for "The Fellowship of the Ring"."""
    name = clean_title(title, keep_subtitle=True)
    return bool(name) and name == clean_title(series_title, keep_subtitle=True)


def same_book_at_number(a: str, b: str, series_title: str, number: float, author: str = "") -> bool:
    """Do two titles at the *same number of the same series* name the same book? Catches what a
    plain ratio misses: other subtitles, UK/US short forms, "Dark Tower II". A real retitling
    ("Dragonseye" / "Red Star Rising") is left for a person to decide."""
    if _is_bare_volume(a, series_title, number) or _is_bare_volume(b, series_title, number):
        return True
    ha, hb = _main_words(a, series_title), _main_words(b, series_title)
    if not ha or not hb:
        return False
    if _pair_ratio(ha, hb) >= FUZZY_OWNED:
        return True
    short, long = sorted((ha, hb), key=len)
    if long.startswith(short + " "):
        return long[len(short) + 1:].split()[0] in _TAIL_LINKS
    if long.endswith(" " + short):
        lead = long[: -len(short) - 1]
        author_words = normalize_text(author)
        return bool(_RETELLING_RE.match(lead)) or (bool(author_words) and lead in (author_words, f"{author_words} s"))
    return False


# -- box sets named in the title -------------------------------------------------------------------

_BOX_RANGE_RE = re.compile(r"\b(?:books|volumes|vols\.?|box(?:ed)? set)[\s,:(]*(\d+)\s*(?:-|\u2013|\u2014|to|through|&|and)\s*(\d+)\b", re.IGNORECASE)
_BOX_WORD_RE = re.compile(r"\b(?:omnibus|box(?:ed)? set|publisher'?s'? pack)\b", re.IGNORECASE)
_COMPLETE_RE = re.compile(r"\bcomplete\b.*\b(series|saga|trilogy|duology|quartet)\b", re.IGNORECASE)
_BOX_SIZE = {"duology": 2, "trilogy": 3, "quartet": 4}


def title_box_range(title: str | None, seq_num: float | None) -> tuple[float, float] | None:
    """Volumes a box set's title says it holds: "Chrysalis, Books 1-3" -> (1, 3), "The Complete
    Blood and Ruin Trilogy" at #1 -> (1, 3). A box set that doesn't say how many ("Publisher's
    Pack", "Complete Series") only counts for its own number. None when it isn't a box set."""
    text = (title or "").replace("\u2019", "'")
    match = _BOX_RANGE_RE.search(text)
    if match:
        start, end = float(match.group(1)), float(match.group(2))
        return (start, end) if end > start else None
    if seq_num is None or title_number(text) is not None:
        return None  # "The Complete Series, Book 2" is one volume
    complete = _COMPLETE_RE.search(text)
    if complete:
        size = _BOX_SIZE.get(complete.group(1).lower(), 1) if seq_num == 1 else 1
        return seq_num, seq_num + size - 1
    return (seq_num, seq_num) if _BOX_WORD_RE.search(text) else None


def boxes_are_volumes(entries: list[tuple[str, str | None]]) -> bool:
    """Does this series count its box sets as its volumes? Star Force is sold as sets of four, and
    "Box Set (5-8)" is #2, not #5 to #8 (Justin, December 24, 2026). True when a box set's number is
    not where its range starts and no single book holds that number. ``entries``: (title, sequence)."""
    boxed: set[float] = set()
    single: set[float] = set()
    for title, seq_raw in entries:
        num, omnibus, _, _ = parse_sequence(seq_raw)
        if num is None or omnibus:
            continue
        box = title_box_range(title, num)
        if box is None:
            single.add(num)
        elif box[0] != num:
            boxed.add(num)
    return bool(boxed - single)


def iso_date(value: str | None) -> str | None:
    if not value:
        return None
    text = str(value).strip()[:10]
    try:
        return date.fromisoformat(text).isoformat()
    except ValueError:
        return None


def is_tba(value: str | None) -> bool:
    return bool(value) and int(str(value)[:4]) >= TBA_YEAR


def classify_release(release_date: str | None, today: date) -> str:
    """PLAN_V3 Step D order: 2100+ -> tba, future -> upcoming, else released (incl. undated)."""
    if release_date is None:
        return "released"
    if is_tba(release_date):
        return "tba"
    return "upcoming" if release_date > today.isoformat() else "released"


def _utc_now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S")


@dataclass
class MatchContext:
    """Per-run state shared by the matcher calls of one catalog sync."""

    today: date
    suppress_all: bool = False  # whole database was empty at run start
    counts: dict[str, int] = field(default_factory=dict)
    # ASINs in the upstream listing being matched (set per series by the catalog sync). An owned
    # book whose own ASIN is listed is that listing entry, so it is never a cross-series match
    # for a *different* entry with the same title ("Cultivating Chaos" #1 and #2).
    # Maps each listed ASIN to its position (None when unnumbered).
    listing_asins: dict[str, float | None] = field(default_factory=dict)
    box_volumes: bool = False  # the series numbers its box sets as volumes (boxes_are_volumes)

    def bump(self, key: str, n: int = 1) -> None:
        self.counts[key] = self.counts.get(key, 0) + n


@dataclass
class SeriesInfo:
    id: str
    title: str
    author_id: str
    tracking_mode: str
    edition_preference: str
    first_sync: bool  # last_synced_at IS NULL


@dataclass
class UpsertResult:
    book_id: str
    action: str  # inserted | merged | review
    confidence: str


# -- narrators ----------------------------------------------------------------------------------


async def upsert_narrator(conn: aiosqlite.Connection, name: str) -> str | None:
    norm = normalize_text(name)
    if not norm:
        return None
    cursor = await conn.execute("SELECT id FROM narrators WHERE normalized_name = ?", (norm,))
    row = await cursor.fetchone()
    await cursor.close()
    if row is not None:
        return row["id"]
    new_id = str(uuid.uuid4())
    await conn.execute(
        "INSERT INTO narrators (id, name, normalized_name) VALUES (?, ?, ?)", (new_id, name.strip(), norm)
    )
    return new_id


async def link_narrators(conn: aiosqlite.Connection, book_id: str, names: list[str]) -> list[str]:
    ids: list[str] = []
    for name in names:
        narrator_id = await upsert_narrator(conn, name)
        if narrator_id and narrator_id not in ids:
            ids.append(narrator_id)
            await conn.execute(
                "INSERT OR IGNORE INTO book_narrators (book_id, narrator_id) VALUES (?, ?)", (book_id, narrator_id)
            )
    return ids


# -- release dates ------------------------------------------------------------------------------


async def capture_release_date(
    conn: aiosqlite.Connection,
    book: aiosqlite.Row | dict[str, Any],
    new_date: str | None,
    provider: str,
    ctx: MatchContext,
    series: SeriesInfo | None,
    emit_events: bool = True,
) -> bool:
    """Write a changed release date with history, then queue date_assigned / date_changed.

    Returns True when the stored date changed. A missing upstream date never erases a stored one.
    """
    new_iso = iso_date(new_date)
    old_iso = book["release_date"]
    if new_iso is None or new_iso == old_iso:
        return False
    if is_tba(new_iso) and book["ownership_status"] in ("owned", "owned_via_omnibus"):
        return False  # a book in the library is released; a placeholder date is noise
    if is_tba(new_iso) and old_iso and not is_tba(old_iso) and old_iso <= ctx.today.isoformat():
        # A placeholder (Audible uses 2200-01-01 for region-locked or withdrawn listings) never
        # turns an already-released book back into TBA.
        return False
    owned = book["ownership_status"] in ("owned", "owned_via_omnibus")

    await conn.execute(
        """
        INSERT INTO release_date_history (book_id, old_date, new_date, source_provider)
        VALUES (?, ?, ?, ?)
        """,
        (book["id"], old_iso, None if is_tba(new_iso) else new_iso, provider),
    )
    await conn.execute(
        """
        UPDATE books SET release_date = ?, release_status = ?, release_date_updated_at = CURRENT_TIMESTAMP
        WHERE id = ?
        """,
        (new_iso, "released" if owned else classify_release(new_iso, ctx.today), book["id"]),
    )
    ctx.bump("dates_changed")

    if not emit_events or owned or is_tba(new_iso):
        return True
    payload = {"book_id": book["id"], "title": book["title"], "old_date": old_iso, "new_date": new_iso}
    if old_iso is None or is_tba(old_iso):
        suppressed = ctx.suppress_all or (series is not None and series.first_sync)
        await queue_event(conn, "date_assigned", payload, suppressed=suppressed, book_id=book["id"],
                          series_id=series.id if series else None, new_date=new_iso)
    elif old_iso > ctx.today.isoformat() or new_iso > ctx.today.isoformat():
        # Only slips that matter: an upcoming date moved, or a released title got a future date.
        # Back-catalogue tidy-ups (2019-01-01 -> 2019-01-03) are recorded in history only.
        await queue_event(conn, "date_changed", payload, suppressed=ctx.suppress_all, book_id=book["id"],
                          series_id=series.id if series else None, new_date=new_iso)
    return True


# -- upsert -------------------------------------------------------------------------------------


def _seq_key(seq_num: float | None) -> float:
    return round(seq_num if seq_num is not None else -1.0, 2)


def _alt_asins(row: aiosqlite.Row | dict[str, Any]) -> list[str]:
    raw = row["alt_asins_json"]
    if not raw:
        return []
    try:
        loaded = json.loads(raw)
    except ValueError:
        return []
    return [str(a) for a in loaded] if isinstance(loaded, list) else []


async def _fetch_one(conn: aiosqlite.Connection, sql: str, params: tuple[Any, ...]) -> aiosqlite.Row | None:
    cursor = await conn.execute(sql, params)
    row = await cursor.fetchone()
    await cursor.close()
    return row


async def _fetch_all(conn: aiosqlite.Connection, sql: str, params: tuple[Any, ...]) -> list[aiosqlite.Row]:
    cursor = await conn.execute(sql, params)
    rows = await cursor.fetchall()
    await cursor.close()
    return list(rows)


async def _row_by_asin(conn: aiosqlite.Connection, asin: str) -> aiosqlite.Row | None:
    return await _fetch_one(conn, "SELECT * FROM books WHERE asin = ?", (asin,)) or await _fetch_one(
        conn,
        "SELECT * FROM books WHERE alt_asins_json IS NOT NULL "
        "AND EXISTS (SELECT 1 FROM json_each(books.alt_asins_json) WHERE json_each.value = ?)",
        (asin,),
    )


async def _author_name(conn: aiosqlite.Connection, author_id: str) -> str:
    row = await _fetch_one(conn, "SELECT name FROM authors WHERE id = ?", (author_id,))
    return row["name"] if row else ""


def _listed_elsewhere(
    cand: aiosqlite.Row, listing: dict[str, float | None] | None, own_asin: str | None, position: float | None
) -> bool:
    """True when the owned candidate is itself another entry of the listing at a *different*
    position ("Cultivating Chaos" #1 vs #2). At the same position it is another edition of the
    same book (Riftwar lists two editions of "Daughter of the Empire" at one number)."""
    if not listing:
        return False
    for asin in {a for a in (cand["asin"], *_alt_asins(cand)) if a}:
        if asin != own_asin and asin in listing and _seq_key(listing[asin]) != _seq_key(position):
            return True
    return False


async def find_match(
    conn: aiosqlite.Connection,
    series: SeriesInfo,
    book: ProviderBook,
    seq_num: float | None,
    norm_title: str,
    is_omnibus: bool = False,
    listing_asins: dict[str, float | None] | None = None,
) -> tuple[aiosqlite.Row | None, str, float]:
    """Return (row, how, score). ``how`` says which rule matched; ``slot_conflict`` means the row is
    only a possible match (Needs review) and ``none`` that there is none."""
    if book.asin:
        row = await _row_by_asin(conn, book.asin)
        if row is not None:
            return row, "asin", 1.0
    for asin in book.regional_asins:
        row = await _row_by_asin(conn, asin)
        if row is not None:
            return row, "regional", 1.0
    hc_id = book.provider_ids.get("hardcover_book_id")
    if hc_id:
        row = await _fetch_one(conn, "SELECT * FROM books WHERE hardcover_book_id = ?", (int(hc_id),))
        if row is not None:
            return row, "hardcover", 1.0
    if book.isbn:
        row = await _fetch_one(conn, "SELECT * FROM books WHERE isbn = ?", (book.isbn,))
        if row is not None:
            return row, "isbn", 1.0

    key = _seq_key(seq_num)
    # Composite: same series (any membership) + same position + same normalized title + edition.
    row = await _fetch_one(
        conn,
        """
        SELECT b.* FROM books b JOIN book_series bs ON bs.book_id = b.id
        WHERE bs.series_id = ? AND round(COALESCE(bs.sequence_num, -1.0), 2) = ?
          AND b.normalized_title = ? AND b.edition_type = ?
        """,
        (series.id, key, norm_title, book.edition_type),
    )
    if row is not None:
        return row, "composite", 1.0

    # Fuzzy within the series: same position (or both unnumbered), same edition and the same
    # omnibus-ness (a "Books 1-3" box set is never the same item as book 1). Position + series
    # make a loose title comparison safe (subtitle forms, "Arc 1", series-name prefixes).
    candidates = await _fetch_all(
        conn,
        """
        SELECT b.* FROM books b JOIN book_series bs ON bs.book_id = b.id
        WHERE bs.series_id = ? AND round(COALESCE(bs.sequence_num, -1.0), 2) = ?
          AND b.edition_type = ? AND b.is_omnibus = ?
        """,
        (series.id, key, book.edition_type, 1 if is_omnibus else 0),
    )
    unnumbered: list[aiosqlite.Row] = []
    if seq_num is not None:
        # Owned items ABS holds without a sequence but with the number in the title
        # ("The Wandering Inn, Volume 2" for Audible's #2 "Fae and Fare").
        unnumbered = await _fetch_all(
            conn,
            """
            SELECT b.* FROM books b JOIN book_series bs ON bs.book_id = b.id
            WHERE bs.series_id = ? AND bs.sequence_num IS NULL AND b.edition_type = ? AND b.is_omnibus = ?
              AND b.ownership_status IN ('owned', 'pending_ingest')
            """,
            (series.id, book.edition_type, 1 if is_omnibus else 0),
        )
        for cand in unnumbered:
            if title_number(cand["title"]) == seq_num:
                return cand, "title_number", 1.0
    best: aiosqlite.Row | None = None
    best_score = 0.0
    for cand in candidates:
        score = loose_title_ratio(book.title, cand["title"], book.subtitle)
        if score > best_score:
            best, best_score = cand, score
    if best is not None and best_score >= FUZZY_OWNED:
        return best, "fuzzy", best_score
    if seq_num is not None:
        # ... or with just the listing's title ("Pawn of Prophecy").
        for cand in unnumbered:
            if not _listed_elsewhere(cand, listing_asins, book.asin, seq_num) \
                    and names_unnumbered(cand["title"], book.title, series.title, seq_num):
                return cand, "unnumbered", 1.0
    if seq_num is not None and candidates:
        author = await _author_name(conn, series.author_id)
        for cand in sorted(candidates, key=lambda c: c["ownership_status"] not in ("owned", "owned_via_omnibus")):
            if same_book_at_number(book.title, cand["title"], series.title, seq_num, author) or (
                cand["ownership_status"] in ("owned", "owned_via_omnibus") and is_series_name(book.title, series.title)
            ):
                return cand, "same_number", 1.0
    if candidates and seq_num is not None and book.subtitle and seq_num in title_numbers(book.subtitle) \
            and _SERIES_SUBTITLE_RE.search(book.subtitle):
        # The listing entry says outright it is this volume ("The Final Empire", subtitle
        # "Mistborn Book 1", at #1 next to "Mistborn" / "Mistborn, Book 1"): another edition of the
        # book already in the slot, whichever of the two was seen first.
        return candidates[0], "edition", 1.0

    # Owned books by the series author filed under another series (or none): ABS keeps a book in
    # the series the family shelved it under ("The Empire Trilogy"), while Audible lists it under
    # the umbrella series ("Riftwar Cycle"). No position context here, so the title must match
    # strictly, and the author's own copy must be owned.
    others = await _fetch_all(
        conn,
        """
        SELECT * FROM books
        WHERE author_id = ? AND edition_type = ? AND is_omnibus = ?
          AND ownership_status IN ('owned', 'owned_via_omnibus', 'pending_ingest')
          AND NOT EXISTS (SELECT 1 FROM book_series bs WHERE bs.book_id = books.id AND bs.series_id = ?)
        """,
        (series.author_id, book.edition_type, 1 if is_omnibus else 0, series.id),
    )
    cross: aiosqlite.Row | None = None
    cross_score = 0.0
    for cand in others:
        if _listed_elsewhere(cand, listing_asins, book.asin, seq_num):
            continue
        score = strict_title_ratio(book.title, cand["title"])
        if score > cross_score:
            cross, cross_score = cand, score
    if cross is not None and cross_score >= FUZZY_CROSS_SERIES:
        return cross, "cross_series", cross_score

    # Only a numbered position the family owns raises the question "is this the book you have?".
    # Similar titles without a number are other books ("Boys Who Taint" / "Boys Who Hunt").
    if seq_num is not None:
        # A different title at a numbered position the family already owns is usually the same
        # book under another title (a retitled re-release, or a listing whose title and subtitle
        # are swapped) or an omnibus numbered like a volume. Listing it as missing would be wrong
        # more often than not, so ask instead (Needs review).
        owned_slot = next((c for c in candidates if c["ownership_status"] in ("owned", "owned_via_omnibus")), None)
        if owned_slot is None and not is_omnibus:
            owned_slot = await _fetch_one(
                conn,
                """
                SELECT b.* FROM books b JOIN book_series bs ON bs.book_id = b.id
                WHERE bs.series_id = ? AND round(COALESCE(bs.sequence_num, -1.0), 2) = ?
                  AND b.edition_type = ? AND b.is_omnibus = 0
                  AND b.ownership_status IN ('owned', 'owned_via_omnibus')
                """,
                (series.id, key, book.edition_type),
            )
        if owned_slot is not None:
            return owned_slot, "slot_conflict", best_score
    return None, "none", max(best_score, cross_score)


async def upsert_upstream_book(
    conn: aiosqlite.Connection,
    series: SeriesInfo,
    book: ProviderBook,
    seq_raw: str | None,
    ctx: MatchContext,
) -> UpsertResult:
    """Merge one upstream title into ``books`` (see module docstring for the precedence)."""
    seq_num, is_omnibus, omni_start, omni_end = parse_sequence(seq_raw)
    if not is_omnibus and not ctx.box_volumes and (box := title_box_range(book.title, seq_num)):
        is_omnibus, (omni_start, omni_end) = True, box
    norm_title = normalize_text(book.title) or "untitled"
    row, how, score = await find_match(conn, series, book, seq_num, norm_title, is_omnibus, ctx.listing_asins)

    if row is not None and how != "slot_conflict":
        await _merge_into(conn, row, series, book, seq_raw, how, ctx)
        ctx.bump(f"matched_{how}")
        return UpsertResult(row["id"], "merged", row["match_confidence"])

    confidence = "needs_review" if how == "slot_conflict" else "exact"
    book_id = await _insert_book(
        conn, series, book, seq_raw, seq_num, is_omnibus, omni_start, omni_end, norm_title, confidence
    )
    ctx.bump("inserted")
    if confidence == "needs_review":
        ctx.bump("needs_review")
    inserted = await _fetch_one(conn, "SELECT * FROM books WHERE id = ?", (book_id,))
    assert inserted is not None
    await capture_release_date(conn, inserted, book.release_date, book.source_provider, ctx, series, emit_events=False)
    await link_narrators(conn, book_id, book.narrators)

    wanted_edition = series.edition_preference in ("both", book.edition_type)
    if series.tracking_mode != "ignored" and wanted_edition and confidence == "exact":
        await queue_event(
            conn,
            "new_announcement",
            {"book_id": book_id, "title": book.title, "series": series.title, "sequence": seq_raw,
             "release_date": iso_date(book.release_date)},
            suppressed=ctx.suppress_all or series.first_sync,
            book_id=book_id,
            series_id=series.id,
        )
    return UpsertResult(book_id, "review" if confidence == "needs_review" else "inserted", confidence)


async def _insert_book(
    conn: aiosqlite.Connection,
    series: SeriesInfo,
    book: ProviderBook,
    seq_raw: str | None,
    seq_num: float | None,
    is_omnibus: bool,
    omni_start: float | None,
    omni_end: float | None,
    norm_title: str,
    confidence: str,
) -> str:
    book_id = str(uuid.uuid4())
    values = [
        book_id, series.id, series.author_id,
        json.dumps(book.authors[1:]) if len(book.authors) > 1 else None,
        book.title, norm_title, seq_raw, seq_num, 1 if is_omnibus else 0, omni_start, omni_end,
        book.asin, book.isbn, book.provider_ids.get("hardcover_book_id"), book.publisher, book.edition_type,
        book.source_provider, classify_release(None, date.today()), confidence, book.description,
        1 if book.audible_plus else (0 if book.audible_plus is False else None), book.runtime_minutes,
    ]
    sql = """
        INSERT INTO books (
            id, series_id, author_id, co_authors_json, title, normalized_title, sequence, sequence_num,
            is_omnibus, omnibus_start, omnibus_end, asin, isbn, hardcover_book_id, publisher, edition_type,
            source_provider, release_status, ownership_status, match_confidence, description,
            audible_plus, runtime_minutes
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'missing', ?, ?, ?, ?)
    """
    try:
        await conn.execute(sql, values)
    except sqlite3.IntegrityError:
        # Same series/sequence/title as an existing row of another edition (or a review row):
        # keep both by making this normalized title distinct.
        values[5] = f"{norm_title} {book.edition_type} {book.source_provider} {book_id[:8]}"
        await conn.execute(sql, values)
    return book_id


async def _merge_into(
    conn: aiosqlite.Connection,
    row: aiosqlite.Row,
    series: SeriesInfo,
    book: ProviderBook,
    seq_raw: str | None,
    how: str,
    ctx: MatchContext,
) -> None:
    updates: dict[str, Any] = {}

    # Identifiers: keep the row's ASIN; a different upstream ASIN becomes an alternate.
    if book.asin and book.asin != row["asin"]:
        if row["asin"] is None:
            taken = await _fetch_one(conn, "SELECT id FROM books WHERE asin = ?", (book.asin,))
            if taken is None:
                updates["asin"] = book.asin
        else:
            alts = _alt_asins(row)
            if book.asin not in alts:
                updates["alt_asins_json"] = json.dumps([*alts, book.asin])
    hc_id = book.provider_ids.get("hardcover_book_id")
    if hc_id and row["hardcover_book_id"] is None:
        updates["hardcover_book_id"] = int(hc_id)
    for column, value in (("isbn", book.isbn), ("publisher", book.publisher), ("description", book.description),
                          ("runtime_minutes", book.runtime_minutes)):
        if value and not row[column]:
            updates[column] = value

    # A series-less ABS row picks up the series it was matched into.
    if row["series_id"] is None:
        updates["series_id"] = series.id
    if row["sequence"] is None and row["manual_sequence"] is None and seq_raw:
        seq_num, is_omnibus, start, end = parse_sequence(seq_raw)
        # The number (or a box set's range) counts in this series: a book whose main series is
        # another one gets it on its membership below, not as its number there.
        placed_here = row["series_id"] in (None, series.id)
        if placed_here:
            updates.update(sequence=seq_raw, sequence_num=seq_num)
        if is_omnibus and not row["omnibus_locked"]:
            updates["is_omnibus"] = 1
            if placed_here:
                updates.update(omnibus_start=start, omnibus_end=end)
    elif row["series_id"] == series.id and not row["omnibus_locked"] and not ctx.box_volumes:
        # Audible numbers "Dirty Broken Savages: Complete Series" 1-4 where the library has just 1:
        # the listing says what the set holds. A range set in Audiobookshelf wins.
        _, listed_range, start, end = parse_sequence(seq_raw)
        is_set = row["is_omnibus"] if row["asin"] is None else row["asin"] in (book.asin, *book.regional_asins)
        # "Books 1-2" is not the bigger set "Books 1-4", even when their titles were matched.
        named = title_box_range(row["title"], row["sequence_num"])
        if named is not None and named[0] != named[1] and named != (start, end):
            is_set = False
        if listed_range and is_set and not parse_sequence(row["sequence"])[1]:
            updates.update(is_omnibus=1, omnibus_start=start, omnibus_end=end)

    if how == "fuzzy" and row["match_confidence"] == "exact" and row["source_provider"] == "abs":
        updates["match_confidence"] = "fuzzy"

    # Prices are written only by catalog_sync.capture_deals (opt-in, shelved for now).
    if book.audible_plus is not None and row["ownership_status"] not in ("owned", "owned_via_omnibus"):
        updates["audible_plus"] = 1 if book.audible_plus else 0

    # Foreign listings of the same book: remember their ASINs, and show the home title for a book
    # that was first stored under the foreign one.
    if book.regional_asins:
        known = json.loads(updates.get("alt_asins_json") or "null") or _alt_asins(row)
        held = updates.get("asin") or row["asin"]
        if row["ownership_status"] == "missing" and row["source_provider"] != "abs" and book.asin \
                and row["asin"] in book.regional_asins:
            updates.update(title=book.title, normalized_title=normalize_text(book.title) or "untitled", asin=book.asin)
            known = [a for a in [*known, held] if a != book.asin]
            held = book.asin
        merged = list(dict.fromkeys(a for a in [*known, *book.regional_asins] if a != held))
        if merged != _alt_asins(row):
            updates["alt_asins_json"] = json.dumps(merged)

    if updates:
        assignments = ", ".join(f"{col} = ?" for col in updates)
        try:
            await conn.execute(f"UPDATE books SET {assignments} WHERE id = ?", (*updates.values(), row["id"]))
        except sqlite3.IntegrityError:
            # Series assignment would collide with an existing row: keep identifiers, skip placement.
            for col in ("title", "normalized_title", "asin", "series_id", "sequence", "sequence_num", "is_omnibus", "omnibus_start", "omnibus_end"):
                updates.pop(col, None)
            if updates:
                assignments = ", ".join(f"{col} = ?" for col in updates)
                await conn.execute(f"UPDATE books SET {assignments} WHERE id = ?", (*updates.values(), row["id"]))

    # Release date: only from a provider at least as authoritative as the row's own source.
    row_rank = PROVIDER_RANK.get(row["source_provider"], 9)
    if book.release_date and (row["release_date"] is None or PROVIDER_RANK.get(book.source_provider, 9) <= row_rank):
        fresh = await _fetch_one(conn, "SELECT * FROM books WHERE id = ?", (row["id"],))
        if fresh is not None:
            await capture_release_date(conn, fresh, book.release_date, book.source_provider, ctx, series)

    # Record that the book is also part of this series (a no-op for its primary series).
    await add_series_membership(conn, row["id"], series.id, seq_raw, "provider")
    await link_narrators(conn, row["id"], book.narrators)


async def add_series_membership(
    conn: aiosqlite.Connection, book_id: str, series_id: str, seq_raw: str | None, source: str
) -> None:
    """Add (or refresh the position of) a secondary series membership. The primary membership is
    owned by the books triggers and is never overwritten here."""
    seq_num = parse_sequence(seq_raw)[0] if seq_raw else None
    await conn.execute(
        """
        INSERT INTO book_series (book_id, series_id, sequence, sequence_num, is_primary, source)
        VALUES (?, ?, ?, ?, 0, ?)
        ON CONFLICT (book_id, series_id) DO UPDATE SET
            sequence = COALESCE(excluded.sequence, book_series.sequence),
            sequence_num = COALESCE(excluded.sequence_num, book_series.sequence_num)
        WHERE book_series.is_primary = 0 AND book_series.source <> 'manual'
        """,
        (book_id, series_id, seq_raw, seq_num, source),
    )


# -- series-level passes ------------------------------------------------------------------------


async def _owned_box_ranges(conn: aiosqlite.Connection, series_id: str) -> list[tuple[str, float, float]]:
    """(edition, first, last) for every owned box set in the series, in *this* series' numbers.

    books.omnibus_start / omnibus_end count in the set's main series. The same set can sit in a second
    series with other numbers ("Mage Errant: Publisher's Pack" is 1-2 there and #1 in The
    Aetheriad), where only that series' own range, or one the title names, counts."""
    ranges: list[tuple[str, float, float]] = []
    for row in await _fetch_all(
        conn,
        """
        SELECT b.title, b.edition_type, b.omnibus_start, b.omnibus_end, bs.sequence, bs.sequence_num, bs.is_primary
        FROM books b JOIN book_series bs ON bs.book_id = b.id AND bs.series_id = ?
        WHERE b.is_omnibus = 1 AND b.ownership_status = 'owned'
        """,
        (series_id,),
    ):
        held = box_range_in_series(row)
        if held is not None:
            ranges.append((row["edition_type"], *held))
    return ranges


def box_range_in_series(row: aiosqlite.Row | dict[str, Any]) -> tuple[float, float] | None:
    """What a box set holds in the numbers of one of its series. ``row``: the book's title,
    omnibus_start and omnibus_end with that series' sequence, sequence_num and is_primary."""
    _, listed_range, start, end = parse_sequence(row["sequence"])
    if row["is_primary"]:
        start, end = row["omnibus_start"], row["omnibus_end"]
    elif not listed_range:
        start, end = title_box_range(row["title"], row["sequence_num"]) or (row["sequence_num"],) * 2
    return (start, end) if start is not None and end is not None else None


async def apply_omnibus_ownership(conn: aiosqlite.Connection, series_id: str, include_ignored: bool = False) -> int:
    """Mark missing volumes covered by an owned omnibus of the same edition as owned_via_omnibus.
    ``include_ignored``: also volumes that were set to ignored when the set was removed."""
    changed = 0
    for edition, start, end in await _owned_box_ranges(conn, series_id):
        cursor = await conn.execute(
            f"""
            UPDATE books SET ownership_status = 'owned_via_omnibus', match_confidence = 'range'
            WHERE ownership_status IN ('missing'{", 'ignored'" if include_ignored else ""})
              AND is_omnibus = 0 AND edition_type = ?
              AND id IN (SELECT book_id FROM book_series WHERE series_id = ? AND sequence_num BETWEEN ? AND ?)
            """,
            (edition, series_id, start, end),
        )
        changed += cursor.rowcount
        await cursor.close()
    return changed


async def release_uncovered_volumes(conn: aiosqlite.Connection, series_id: str, status: str = "missing") -> int:
    """Volumes that only counted as owned through a box set, when no owned set holds them any more
    (it left the library, or its range was corrected), get ``status``."""
    volumes = await _fetch_all(
        conn,
        """
        SELECT b.id, b.edition_type, b.release_date FROM books b JOIN book_series bs ON bs.book_id = b.id AND bs.series_id = ?
        WHERE b.ownership_status = 'owned_via_omnibus' AND b.abs_item_id IS NULL
        """,
        (series_id,),
    )
    ranges: dict[str, list[tuple[str, float, float]]] = {}
    released = 0
    for volume in volumes:
        covered = False
        for place in await _fetch_all(
            conn, "SELECT series_id, sequence_num FROM book_series WHERE book_id = ? AND sequence_num IS NOT NULL",
            (volume["id"],),
        ):
            sid = place["series_id"]
            if sid not in ranges:
                ranges[sid] = await _owned_box_ranges(conn, sid)
            covered = covered or any(
                edition == volume["edition_type"] and start <= place["sequence_num"] <= end
                for edition, start, end in ranges[sid])
        if not covered:
            # Owned books count as released, whatever their date; this one goes by its date again.
            await conn.execute(
                "UPDATE books SET ownership_status = ?, match_confidence = 'exact', release_status = ? WHERE id = ?",
                (status, classify_release(volume["release_date"], date.today()), volume["id"]))
            released += 1
    return released


async def mark_title_box_sets(conn: aiosqlite.Connection, series_id: str) -> int:
    """Flag books numbered like one volume whose title says box set ("Chrysalis, Books 1-3" at #1),
    so an owned one counts for the volumes in it and a missing one is never wanted. Books someone
    tracked by link are left alone."""
    rows = await _fetch_all(
        conn,
        """
        SELECT b.id, b.title, COALESCE(b.manual_sequence, b.sequence_num, bs.sequence_num) AS sequence_num
        FROM books b JOIN book_series bs ON bs.book_id = b.id AND bs.series_id = ?
        WHERE b.is_omnibus = 0 AND b.omnibus_locked = 0 AND b.watched = 0
          AND b.ownership_status IN ('owned', 'pending_ingest', 'missing')
        """,
        (series_id,),
    )
    marked = 0
    for row in rows:
        box = title_box_range(row["title"], row["sequence_num"])
        if box:
            await conn.execute(
                "UPDATE books SET is_omnibus = 1, omnibus_start = ?, omnibus_end = ? WHERE id = ?", (*box, row["id"]))
            marked += 1
    return marked


async def series_entries(conn: aiosqlite.Connection, series_id: str) -> list[tuple[str, str | None]]:
    rows = await _fetch_all(
        conn, "SELECT b.title, bs.sequence FROM books b JOIN book_series bs ON bs.book_id = b.id AND bs.series_id = ?",
        (series_id,))
    return [(r["title"], r["sequence"]) for r in rows]


async def unmark_title_box_sets(conn: aiosqlite.Connection, series_id: str) -> int:
    """For a series that counts box sets as volumes: undo marks made from titles, and put volumes
    that only counted as owned through them back to missing. Sets whose number is a range in
    Audiobookshelf or upstream ("5-8") keep it."""
    rows = await _fetch_all(
        conn,
        "SELECT b.id, bs.sequence FROM books b JOIN book_series bs ON bs.book_id = b.id AND bs.series_id = ? "
        "WHERE b.is_omnibus = 1 AND b.omnibus_locked = 0",
        (series_id,),
    )
    wrong = [r["id"] for r in rows if parse_sequence(r["sequence"])[0] is not None and not parse_sequence(r["sequence"])[1]]
    for book_id in wrong:
        await conn.execute(
            "UPDATE books SET is_omnibus = 0, omnibus_start = NULL, omnibus_end = NULL WHERE id = ?", (book_id,))
    await release_uncovered_volumes(conn, series_id)
    return len(wrong)


async def settle_reviews(conn: aiosqlite.Connection, series: SeriesInfo) -> int:
    """Look again at the series' undecided Needs review rows. Same book as another row at that
    number: fold it in. No owned book at that number in any of its series: it is simply missing.
    Otherwise it keeps waiting. Decisions people made are never touched (they are not
    ``needs_review`` any more)."""
    waiting = await _fetch_all(
        conn,
        """
        SELECT b.*, bs.sequence_num AS member_seq FROM books b
        JOIN book_series bs ON bs.book_id = b.id AND bs.series_id = ?
        WHERE b.match_confidence = 'needs_review' AND b.ownership_status = 'missing'
        """,
        (series.id,),
    )
    settled = 0
    for row in waiting:
        slot = await _fetch_all(
            conn,
            """
            SELECT DISTINCT o.*, s.title AS slot_series, rs.sequence_num AS slot_number, a.name AS slot_author
            FROM book_series rs JOIN book_series os ON os.series_id = rs.series_id
                 AND round(os.sequence_num, 2) = round(rs.sequence_num, 2)
            JOIN books o ON o.id = os.book_id JOIN series s ON s.id = rs.series_id
            JOIN authors a ON a.id = s.author_id
            WHERE rs.book_id = ? AND o.id <> rs.book_id AND o.edition_type = ? AND o.is_omnibus = ?
              AND o.match_confidence <> 'needs_review' AND o.ownership_status <> 'ignored'
            ORDER BY o.ownership_status NOT IN ('owned', 'owned_via_omnibus')
            """,
            (row["id"], row["edition_type"], row["is_omnibus"]),
        )
        same = next(
            (o for o in slot
             if loose_title_ratio(row["title"], o["title"]) >= FUZZY_OWNED
             or same_book_at_number(row["title"], o["title"], o["slot_series"], o["slot_number"], o["slot_author"])
             or (o["ownership_status"] in ("owned", "owned_via_omnibus")
                 and is_series_name(row["title"], o["slot_series"]))),
            None,
        )
        if same is not None:
            await _fold_into(conn, row, same)
        elif not any(o["ownership_status"] in ("owned", "owned_via_omnibus") for o in slot):
            await conn.execute("UPDATE books SET match_confidence = 'exact' WHERE id = ?", (row["id"],))
        else:
            continue
        settled += 1
    return settled


async def refresh_release_status(conn: aiosqlite.Connection, today: date, series_id: str | None = None) -> None:
    """Re-classify release_status (dates move from upcoming to released as days pass)."""
    where = "WHERE series_id = ?" if series_id else ""
    params: tuple[Any, ...] = (series_id,) if series_id else ()
    rows = await _fetch_all(
        conn, f"SELECT id, release_date, release_status, ownership_status FROM books {where}", params
    )
    for row in rows:
        # A book in the library has been released, whatever placeholder date a provider holds.
        owned = row["ownership_status"] in ("owned", "owned_via_omnibus")
        status = "released" if owned else classify_release(row["release_date"], today)
        if status != row["release_status"]:
            await conn.execute("UPDATE books SET release_status = ? WHERE id = ?", (status, row["id"]))


async def check_narrator_continuity(
    conn: aiosqlite.Connection, series: SeriesInfo, ctx: MatchContext
) -> int:
    """Flag missing/upcoming books whose narrators share nobody with the series' established voice."""
    rows = await _fetch_all(
        conn,
        """
        SELECT b.id, b.title, b.ownership_status, b.edition_type, b.narrator_mismatch,
               bs.sequence_num AS seq,
               group_concat(bn.narrator_id) AS narrator_ids
        FROM books b JOIN book_series bs ON bs.book_id = b.id AND bs.series_id = ?
        LEFT JOIN book_narrators bn ON bn.book_id = b.id
        WHERE bs.sequence_num IS NOT NULL AND b.is_omnibus = 0
        GROUP BY b.id
        ORDER BY seq
        """,
        (series.id,),
    )
    flagged = 0
    # Reference set per edition: the latest *owned* volume's narrators (what the family has been
    # listening to), falling back to the previous volume when nothing earlier is owned.
    last_owned: dict[str, set[str]] = {}
    last_any: dict[str, set[str]] = {}
    for row in rows:
        narrators = set((row["narrator_ids"] or "").split(",")) - {""}
        edition = row["edition_type"]
        reference = last_owned.get(edition) or last_any.get(edition)
        mismatch = 0
        if row["ownership_status"] == "missing" and narrators and reference and not (narrators & reference):
            mismatch = 1
            flagged += 1
            for narrator_id in sorted(narrators):
                await queue_event(
                    conn,
                    "narrator_change",
                    {"book_id": row["id"], "title": row["title"], "series": series.title},
                    suppressed=ctx.suppress_all or series.first_sync,
                    book_id=row["id"],
                    series_id=series.id,
                    narrator_id=narrator_id,
                )
        if mismatch != row["narrator_mismatch"]:
            await conn.execute("UPDATE books SET narrator_mismatch = ? WHERE id = ?", (mismatch, row["id"]))
        if narrators:
            last_any[edition] = narrators
            if row["ownership_status"] in ("owned", "owned_via_omnibus"):
                last_owned[edition] = narrators
    return flagged


async def refresh_owned_editions(conn: aiosqlite.Connection) -> int:
    """Set edition_type on ABS-owned rows from their publisher/title (GraphicAudio etc.)."""
    rows = await _fetch_all(
        conn, "SELECT id, title, publisher, edition_type FROM books WHERE source_provider = 'abs'", ()
    )
    changed = 0
    for row in rows:
        edition = detect_edition_type(publisher=row["publisher"], title=row["title"])
        if edition != row["edition_type"]:
            try:
                await conn.execute("UPDATE books SET edition_type = ? WHERE id = ?", (edition, row["id"]))
                changed += 1
            except sqlite3.IntegrityError:
                continue
    return changed


async def rebuild_search_index(conn: aiosqlite.Connection) -> int:
    """Rebuild ``search_fts`` from authors, series, books and narrators (one transaction)."""
    await conn.execute("DELETE FROM search_fts")
    await conn.execute(
        """
        INSERT INTO search_fts (entity_type, entity_id, author_name, series_title, book_title, narrator, asin, isbn)
        SELECT 'author', a.id, a.name, NULL, NULL, NULL, a.audible_author_asin, NULL
        FROM authors a WHERE a.ignored = 0
        """
    )
    await conn.execute(
        """
        INSERT INTO search_fts (entity_type, entity_id, author_name, series_title, book_title, narrator, asin, isbn)
        SELECT 'series', s.id, a.name, s.title, NULL, NULL, s.audible_series_asin, NULL
        FROM series s JOIN authors a ON a.id = s.author_id
        """
    )
    await conn.execute(
        """
        INSERT INTO search_fts (entity_type, entity_id, author_name, series_title, book_title, narrator, asin, isbn)
        SELECT 'book', b.id, a.name,
               COALESCE((SELECT group_concat(s2.title, ' | ') FROM book_series bs JOIN series s2 ON s2.id = bs.series_id
                         WHERE bs.book_id = b.id), s.title),
               b.title,
               (SELECT group_concat(n.name, ' ') FROM book_narrators bn JOIN narrators n ON n.id = bn.narrator_id
                WHERE bn.book_id = b.id),
               trim(COALESCE(b.asin, '') || ' ' || COALESCE(
                   (SELECT group_concat(value, ' ') FROM json_each(b.alt_asins_json)), '')),
               b.isbn
        FROM books b JOIN authors a ON a.id = b.author_id LEFT JOIN series s ON s.id = b.series_id
        """
    )
    await conn.execute(
        """
        INSERT INTO search_fts (entity_type, entity_id, author_name, series_title, book_title, narrator, asin, isbn)
        SELECT 'narrator', n.id, NULL, NULL, NULL, n.name, NULL, NULL FROM narrators n
        """
    )
    row = await _fetch_one(conn, "SELECT count(*) AS n FROM search_fts", ())
    return int(row["n"]) if row else 0


async def reconcile_owned_duplicates(
    conn: aiosqlite.Connection, series: SeriesInfo, listing_asins: dict[str, float | None] | None = None
) -> int:
    """Fold upstream 'missing' rows into an owned row for the same book.

    Two ways a duplicate appears: the ABS sync matches new library items only by ABS id, ASIN
    and exact title, so an item acquired without an ASIN and with a slightly different title
    lands next to the upstream row; and an owned book filed under another series (or under none)
    is invisible to a series-scoped match. Before each series sync, such pairs are merged: the
    owned row takes the upstream identifiers, date, history, narrators and series memberships,
    and the upstream row is deleted.
    """
    upstream = await _fetch_all(
        conn,
        """
        SELECT b.*, bs.sequence_num AS member_seq, bs.sequence AS member_sequence FROM books b
        JOIN book_series bs ON bs.book_id = b.id AND bs.series_id = ?
        WHERE b.ownership_status = 'missing' AND b.source_provider <> 'abs'
        ORDER BY bs.sequence_num
        """,
        (series.id,),
    )
    merged = 0
    numbered: set[str] = set()  # unnumbered books just joined to a number: not another number's book too
    for up in upstream:
        key = _seq_key(up["member_seq"])
        same_slot = await _fetch_all(
            conn,
            """
            SELECT b.* FROM books b JOIN book_series bs ON bs.book_id = b.id AND bs.series_id = ?
            WHERE b.source_provider = 'abs' AND b.ownership_status IN ('owned', 'pending_ingest')
              AND b.edition_type = ? AND b.is_omnibus = ?
              AND round(COALESCE(bs.sequence_num, -1.0), 2) = ?
            """,
            (series.id, up["edition_type"], up["is_omnibus"], key),
        )
        best = max(same_slot, key=lambda r: loose_title_ratio(up["title"], r["title"]), default=None)
        if best is not None and loose_title_ratio(up["title"], best["title"]) < FUZZY_OWNED:
            best = None
        if best is None and up["member_seq"] is not None:
            # In this series in the library, but without a number.
            unnumbered = await _fetch_all(
                conn,
                """
                SELECT b.* FROM books b JOIN book_series bs ON bs.book_id = b.id AND bs.series_id = ?
                WHERE b.source_provider = 'abs' AND b.ownership_status IN ('owned', 'pending_ingest')
                  AND b.edition_type = ? AND b.is_omnibus = ? AND bs.sequence_num IS NULL
                """,
                (series.id, up["edition_type"], up["is_omnibus"]),
            )
            best = next((r for r in unnumbered
                         if r["id"] not in numbered
                         and not _listed_elsewhere(r, listing_asins, up["asin"], up["member_seq"])
                         and names_unnumbered(r["title"], up["title"], series.title, up["member_seq"])), None)
            if best is not None:
                numbered.add(best["id"])
        if best is None:
            elsewhere = await _fetch_all(
                conn,
                """
                SELECT * FROM books
                WHERE author_id = ? AND source_provider = 'abs'
                  AND ownership_status IN ('owned', 'pending_ingest')
                  AND edition_type = ? AND is_omnibus = ? AND id <> ?
                  AND NOT EXISTS (SELECT 1 FROM book_series bs WHERE bs.book_id = books.id AND bs.series_id = ?)
                """,
                (up["author_id"], up["edition_type"], up["is_omnibus"], up["id"], series.id),
            )
            # Same guard as find_match: an owned book that is another listing entry elsewhere.
            elsewhere = [r for r in elsewhere if not _listed_elsewhere(r, listing_asins, up["asin"], up["member_seq"])]
            best = max(elsewhere, key=lambda r: strict_title_ratio(up["title"], r["title"]), default=None)
            if best is None or strict_title_ratio(up["title"], best["title"]) < FUZZY_CROSS_SERIES:
                continue
        await _fold_into(conn, up, best)
        merged += 1
    return merged


async def detach_moved_asins(conn: aiosqlite.Connection, listing: dict[str, float | None], book: ProviderBook) -> int:
    """A foreign edition once joined to the wrong listing (by a wrong number upstream) and now
    paired with ``book``: take its ASIN off the other listing's row, or the two would be folded. When
    the foreign edition is the owned one, the wrong listing's ASIN is on its row instead: that comes
    off, so the other book gets a row of its own again."""
    moved = 0
    for asin in book.regional_asins:
        own = await _fetch_one(conn, "SELECT * FROM books WHERE asin = ?", (asin,))
        if own is not None and book.asin in listing:
            alts = _alt_asins(own)
            kept = [a for a in alts if a not in listing or listing[a] == listing[book.asin]]
            if kept != alts:
                await conn.execute("UPDATE books SET alt_asins_json = ? WHERE id = ?",
                                   (json.dumps(kept) if kept else None, own["id"]))
                moved += 1
        for row in await _fetch_all(
            conn,
            "SELECT * FROM books WHERE asin IS NOT NULL AND asin <> ? AND alt_asins_json IS NOT NULL "
            "AND EXISTS (SELECT 1 FROM json_each(books.alt_asins_json) WHERE json_each.value = ?)",
            (book.asin, asin),
        ):
            alts = _alt_asins(row)
            if row["asin"] in listing and row["asin"] not in book.regional_asins and book.asin not in alts:
                kept = [a for a in alts if a != asin]
                await conn.execute("UPDATE books SET alt_asins_json = ? WHERE id = ?",
                                   (json.dumps(kept) if kept else None, row["id"]))
                moved += 1
    return moved


async def drop_placeholder_rows(
    conn: aiosqlite.Connection, placeholders: list[ProviderBook], listed: list[tuple[ProviderBook, str | None]]
) -> int:
    """Remove books stored earlier from Audible's placeholder listings (never sold). A row that also
    stands for a real listing (joined to it before, or the same title at the same number) becomes
    that one, so it is not announced as new and stays ignored if it was. Books in the library, being
    acquired, marked owned by hand or ignored stay."""
    real = {b.asin: b for b, _ in listed if b.asin}
    dropped = 0
    for placeholder in placeholders:
        row = await _fetch_one(conn, "SELECT * FROM books WHERE asin = ?", (placeholder.asin,))
        if row is None or row["source_provider"] == "abs" or row["abs_item_id"] is not None \
                or row["ownership_status"] in ("owned", "pending_ingest"):
            continue
        alts = [a for a in _alt_asins(row) if a != placeholder.asin]
        number = row["manual_sequence"] if row["manual_sequence"] is not None else row["sequence_num"]
        book = next((real[a] for a in alts if a in real), None) or next(
            (b for b, seq in listed if b.asin and number is not None and parse_sequence(seq)[0] == number
             and b.edition_type == row["edition_type"]
             and strict_title_ratio(b.title, row["title"]) >= FUZZY_CROSS_SERIES), None)
        if book is not None:
            rest = [a for a in alts if a != book.asin]
            # The real title, unless the placeholder's says more: "Gauntlet Wars: Mind Raider" is sold as
            # just "Gauntlet Wars", and without the rest it passes for an owned sibling (laptop test,
            # December 27, 2026).
            title = book.title
            if _has_subtitle(row["title"]) and not _has_subtitle(title) and clean_title(row["title"]) == clean_title(title):
                title = row["title"]
            try:
                await conn.execute(
                    # Its made-up date (2200) becoming the real one is no news to send out.
                    "UPDATE books SET asin = ?, alt_asins_json = ?, title = ?, normalized_title = ?, publisher = ?, "
                    "release_date = ? WHERE id = ?",
                    (book.asin, json.dumps(rest) if rest else None, title, normalize_text(title) or "untitled",
                     book.publisher, iso_date(book.release_date), row["id"]))
                continue
            except sqlite3.IntegrityError:
                pass  # the real listing already has a row of its own
        if row["ownership_status"] == "ignored" and book is None:
            continue  # out of sight already; deleting it would forget the decision
        await conn.execute("DELETE FROM books WHERE id = ?", (row["id"],))
        dropped += 1
    return dropped


async def fold_regional_rows(conn: aiosqlite.Connection, book: ProviderBook) -> int:
    """Rows stored earlier for the home and foreign titles of one book become one row: the owned
    one, else the home title's. Rows someone ignored are left as they are."""
    if not book.regional_asins:
        return 0
    rows: list[aiosqlite.Row] = []
    for asin in filter(None, [book.asin, *book.regional_asins]):
        row = await _row_by_asin(conn, asin)
        if row is not None and row["ownership_status"] != "ignored" and all(r["id"] != row["id"] for r in rows):
            rows.append(row)
    keeper = next((r for r in rows if r["ownership_status"] != "missing"), rows[0] if rows else None)
    folded = 0
    for row in rows:
        if keeper is None or row["id"] == keeper["id"]:
            continue
        if row["ownership_status"] == "missing" and row["source_provider"] != "abs":
            await _fold_into(conn, row, keeper)
            keeper = await _fetch_one(conn, "SELECT * FROM books WHERE id = ?", (keeper["id"],))
            folded += 1
    return folded


async def position_holder(
    conn: aiosqlite.Connection, book_id: str, series_id: str | None, seq_num: float | None, norm_title: str
) -> str | None:
    """The library book, other than ``book_id``, that has this title at this position in the series."""
    row = await _fetch_one(
        conn,
        """
        SELECT id FROM books WHERE series_id = ? AND round(COALESCE(manual_sequence, sequence_num, -1.0), 2) = ?
          AND normalized_title = ? AND id <> ? AND abs_item_id IS NOT NULL
        """,
        (series_id, _seq_key(seq_num), norm_title, book_id),
    )
    return row["id"] if row else None


async def fold_same_position(
    conn: aiosqlite.Connection, book_id: str, series_id: str | None, seq_num: float | None, norm_title: str
) -> set[str]:
    """Fold the copy listed under this title at this position in the series into the owned ``book_id``: one
    that is no library item, whether missing, Acquiring, ignored, owned through a box set or marked owned
    by hand. Returns the ids of the rows that are gone."""
    twins = await _fetch_all(
        conn,
        """
        SELECT * FROM books WHERE series_id = ? AND round(COALESCE(manual_sequence, sequence_num, -1.0), 2) = ?
          AND normalized_title = ? AND id <> ? AND abs_item_id IS NULL
        """,
        (series_id, _seq_key(seq_num), norm_title, book_id),
    )
    for twin in twins:
        owned = await _fetch_one(conn, "SELECT * FROM books WHERE id = ?", (book_id,))
        await _fold_into(conn, twin, owned)
    return {t["id"] for t in twins}


async def forget_wrong_match(conn: aiosqlite.Connection, book_id: str, item_asin: str | None) -> None:
    """The number or ASIN of a library book was corrected in Audiobookshelf: drop what the catalog sync
    joined to it under the old one (other listings' ASINs, ISBN, series links), so that those listings can be
    books of their own again. The next catalog sync finds the right ones. ``item_asin``, the one the item
    has in Audiobookshelf, is kept when the book knows it as another edition's."""
    book = await _fetch_one(conn, "SELECT alt_asins_json FROM books WHERE id = ?", (book_id,))
    kept = [a for a in _alt_asins(book) if a == item_asin] if book else []
    await conn.execute("UPDATE books SET alt_asins_json = ?, isbn = NULL, hardcover_book_id = NULL WHERE id = ?",
                       (json.dumps(kept) if kept else None, book_id))
    await conn.execute(
        "DELETE FROM book_series WHERE book_id = ? AND is_primary = 0 AND source = 'provider'", (book_id,))


async def switch_edition_asin(conn: aiosqlite.Connection, book_id: str, asin: str) -> None:
    """The library book now has the ASIN of another edition it already knew: the two change places."""
    book = await _fetch_one(conn, "SELECT asin, alt_asins_json FROM books WHERE id = ?", (book_id,))
    alts = [book["asin"], *(a for a in _alt_asins(book) if a != asin)]
    await conn.execute("UPDATE books SET asin = NULL, alt_asins_json = ? WHERE id = ?", (json.dumps(alts), book_id))


async def replace_wrong_asin(conn: aiosqlite.Connection, book_id: str, asin: str | None) -> set[str]:
    """Give a library book the ASIN corrected in Audiobookshelf (None: taken off there), and drop the details that came with the
    wrong one. Returns the ids of the rows that are gone (see :func:`take_asin`)."""
    await forget_wrong_match(conn, book_id, None)
    await conn.execute(
        "UPDATE books SET asin = NULL, publisher = NULL, description = NULL, release_date = NULL, "
        "runtime_minutes = NULL WHERE id = ?", (book_id,))
    await conn.execute("DELETE FROM book_narrators WHERE book_id = ?", (book_id,))
    return await take_asin(conn, book_id, asin) if asin else set()


async def take_asin(conn: aiosqlite.Connection, book_id: str, asin: str) -> set[str]:
    """Give a library book without an ASIN the one its item has. A copy listed under it that is no
    library item is folded in; when a book in the library holds it, nothing changes. Returns the ids of the
    rows that are gone."""
    if await _fetch_one(conn, "SELECT id FROM books WHERE asin = ?", (asin,)) is None:
        await conn.execute("UPDATE books SET asin = ? WHERE id = ?", (asin, book_id))
        return set()
    holder = await _fetch_one(conn, "SELECT * FROM books WHERE asin = ? AND id <> ? AND abs_item_id IS NULL",
                              (asin, book_id))
    if holder is None:
        return set()
    owned = await _fetch_one(conn, "SELECT * FROM books WHERE id = ?", (book_id,))
    await _fold_into(conn, holder, owned)
    return {holder["id"]}


async def _fold_into(conn: aiosqlite.Connection, up: aiosqlite.Row, owned: aiosqlite.Row) -> None:
    """Move an upstream duplicate's history, notifications, narrators and memberships onto the
    owned row, delete it, then copy over identifiers the owned row lacks."""
    await conn.execute("UPDATE release_date_history SET book_id = ? WHERE book_id = ?", (owned["id"], up["id"]))
    # Alerts raised while the row looked missing ("new book", "date changed") are about a book the
    # family owns: keep them for history but never deliver them.
    await conn.execute(
        "UPDATE notifications_log SET book_id = ?, delivery_status = CASE WHEN delivery_status = 'queued' "
        "THEN 'suppressed' ELSE delivery_status END WHERE book_id = ?",
        (owned["id"], up["id"]),
    )
    await conn.execute(
        "INSERT OR IGNORE INTO book_narrators (book_id, narrator_id) SELECT ?, narrator_id FROM book_narrators WHERE book_id = ?",
        (owned["id"], up["id"]),
    )
    # "No longer wanted" requests and decisions; one open request per book, so a second one is dropped.
    await conn.execute("UPDATE OR IGNORE removal_requests SET book_id = ? WHERE book_id = ?", (owned["id"], up["id"]))
    memberships = await _fetch_all(
        conn, "SELECT series_id, sequence FROM book_series WHERE book_id = ?", (up["id"],)
    )
    await conn.execute("DELETE FROM books WHERE id = ?", (up["id"],))
    alts = _alt_asins(owned)
    new_asin = None
    if up["asin"] and up["asin"] != owned["asin"]:
        if owned["asin"] is None:
            new_asin = up["asin"]
        elif up["asin"] not in alts:
            alts = [*alts, up["asin"]]
    await conn.execute(
        """
        UPDATE books SET
            asin = COALESCE(asin, ?), alt_asins_json = ?, isbn = COALESCE(isbn, ?),
            hardcover_book_id = COALESCE(hardcover_book_id, ?),
            release_date = COALESCE(release_date, ?),
            release_status = CASE WHEN ownership_status = 'missing' THEN release_status ELSE 'released' END,
            match_confidence = CASE WHEN match_confidence = 'exact' THEN 'fuzzy' ELSE match_confidence END
        WHERE id = ?
        """,
        (new_asin, json.dumps(alts) if alts else None, up["isbn"], up["hardcover_book_id"],
         None if is_tba(up["release_date"]) else up["release_date"], owned["id"]),
    )
    if up["omnibus_locked"] and not owned["omnibus_locked"]:  # a box range someone typed in
        await conn.execute(
            "UPDATE books SET is_omnibus = 1, omnibus_start = ?, omnibus_end = ?, omnibus_locked = 1 WHERE id = ?",
            (up["omnibus_start"], up["omnibus_end"], owned["id"]))
    for m in memberships:
        if owned["series_id"] is None:
            await conn.execute(
                "UPDATE books SET series_id = ?, sequence = COALESCE(sequence, ?), "
                "sequence_num = COALESCE(sequence_num, ?) WHERE id = ? AND series_id IS NULL",
                (m["series_id"], m["sequence"], parse_sequence(m["sequence"])[0], owned["id"]),
            )
        await add_series_membership(conn, owned["id"], m["series_id"], m["sequence"], "provider")
