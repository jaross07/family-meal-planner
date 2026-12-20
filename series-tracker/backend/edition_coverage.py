"""Owning another edition of a book counts as owning it (Justin, December 19, 2026).

A missing standard edition is hidden from Missing when the family owns the full dramatized
edition of the same book, and the other way round. Dramatized adaptations are often released in
parts ("A Court of Thorns and Roses (Part 1 of 2)"), so a split edition only counts once every
part is owned:

* an owned other-edition copy without a part marker is the full book;
* otherwise the owned parts must be 1..N, where N is the largest of the declared total
  ("of 3") and the highest part number known for that book (owned or not), so a part that is
  announced, upcoming or ignored but not owned keeps the book on Missing.

Other-edition copies of the same book are found by author plus either the same title (edition
and part markers removed) or the same numbered position in a shared series. A series set to
``both`` editions wants every edition, so nothing is hidden there.

The result is stored in ``books.covered_by_edition``; ``v_missing_books`` leaves those rows out.
Recomputed after every ABS and catalog sync and after any change made in the UI.
"""

from __future__ import annotations

import re
from collections import defaultdict
from typing import Any

import aiosqlite

from backend.matcher import clean_title

OWNED = ("owned", "owned_via_omnibus")
_WORD_NUMBERS = {"one": 1, "two": 2, "three": 3, "four": 4, "five": 5, "six": 6, "seven": 7, "eight": 8}
_ROMAN = {"i": 1, "ii": 2, "iii": 3, "iv": 4, "v": 5, "vi": 6, "vii": 7, "viii": 8}
_NUM = r"(\d{1,2}|one|two|three|four|five|six|seven|eight|i{1,3}|iv|vi{0,3}|v)"
# "Part 2", "Pt. 2 of 3", "Part Two" and GraphicAudio's bare "(2 of 5)".
_PART_RE = re.compile(
    rf"\b(?:part|pt\.?)\s*{_NUM}\b(?:\s*(?:of|/)\s*{_NUM}\b)?|\(\s*{_NUM}\s+of\s+{_NUM}\s*\)",
    re.IGNORECASE,
)


def _number(token: str | None) -> int | None:
    if not token:
        return None
    token = token.lower()
    if token.isdigit():
        return int(token)
    return _WORD_NUMBERS.get(token) or _ROMAN.get(token)


def part_info(title: str | None) -> tuple[int | None, int | None]:
    """'X (Part 2 of 3)' and 'X (2 of 3)' -> (2, 3); 'X, Part One' -> (1, None); else (None, None)."""
    match = _PART_RE.search(title or "")
    if not match:
        return None, None
    if match.group(1) is not None:
        return _number(match.group(1)), _number(match.group(2))
    return _number(match.group(3)), _number(match.group(4))


def base_title(title: str | None) -> str:
    """The book's own title with edition and part markers removed."""
    return clean_title(_PART_RE.sub(" ", title or ""))


def _covers(copies: list[dict[str, Any]]) -> bool:
    """Do the other-edition copies of one book add up to the full book being owned?"""
    owned = [c for c in copies if c["ownership_status"] in OWNED]
    if not owned:
        return False
    if any(part_info(c["title"])[0] is None for c in owned):
        return True  # a complete copy
    parts = [part_info(c["title"]) for c in copies]
    known = [p for p, _ in parts if p is not None]
    totals = [t for _, t in parts if t is not None]
    needed = max(known + totals)
    have = {part_info(c["title"])[0] for c in owned}
    return all(n in have for n in range(1, needed + 1))


async def refresh_edition_coverage(conn: aiosqlite.Connection) -> int:
    """Recompute ``books.covered_by_edition``. Returns the number of rows changed. The caller
    holds the write lock and commits."""
    cursor = await conn.execute(
        """
        SELECT b.id, b.author_id, b.title, b.edition_type, b.ownership_status, b.covered_by_edition,
               COALESCE(s.edition_preference, 'standard') AS edition_preference
        FROM books b LEFT JOIN series s ON s.id = b.series_id
        WHERE b.is_omnibus = 0
        """
    )
    books = [dict(r) for r in await cursor.fetchall()]
    await cursor.close()
    cursor = await conn.execute("SELECT book_id, series_id, sequence_num FROM book_series WHERE sequence_num IS NOT NULL")
    positions: dict[str, set[tuple[str, float]]] = defaultdict(set)
    for row in await cursor.fetchall():
        positions[row["book_id"]].add((row["series_id"], float(row["sequence_num"])))
    await cursor.close()

    by_title: dict[tuple[str, str, str], list[dict[str, Any]]] = defaultdict(list)
    by_position: dict[tuple[str, str, str, float], list[dict[str, Any]]] = defaultdict(list)
    for book in books:
        book["base"] = base_title(book["title"])
        if book["base"]:
            by_title[(book["author_id"], book["edition_type"], book["base"])].append(book)
        for series_id, seq in positions.get(book["id"], ()):
            if seq == int(seq):
                by_position[(book["author_id"], book["edition_type"], series_id, seq)].append(book)

    changed = 0
    for book in books:
        covered = False
        if book["ownership_status"] == "missing" and book["edition_preference"] != "both":
            other = "dramatized" if book["edition_type"] == "standard" else "standard"
            copies: dict[str, dict[str, Any]] = {}
            if book["base"]:
                for c in by_title.get((book["author_id"], other, book["base"]), ()):
                    copies[c["id"]] = c
            for series_id, seq in positions.get(book["id"], ()):
                if seq == int(seq):
                    for c in by_position.get((book["author_id"], other, series_id, seq), ()):
                        copies[c["id"]] = c
                        # Parts of a positioned copy share its title, not always its position.
                        for p in by_title.get((book["author_id"], other, c["base"]), ()):
                            copies[p["id"]] = p
            covered = bool(copies) and _covers(list(copies.values()))
        if int(covered) != int(book["covered_by_edition"] or 0):
            await conn.execute("UPDATE books SET covered_by_edition = ? WHERE id = ?", (int(covered), book["id"]))
            changed += 1
    return changed
