"""Owning the other edition counts as owning the book; split dramatized editions need every part."""

from __future__ import annotations

import uuid
from pathlib import Path
from typing import Any

from backend.db import init_db, open_db
from backend.edition_coverage import refresh_edition_coverage
from backend.normalize import normalize_text


async def _library(tmp_path: Path, books: list[dict[str, Any]], preference: str = "standard") -> tuple[Path, dict[str, str]]:
    db = tmp_path / "tracker.db"
    await init_db(db)
    author, series = str(uuid.uuid4()), str(uuid.uuid4())
    ids: dict[str, str] = {}
    async with open_db(db) as conn:
        await conn.execute("INSERT INTO authors (id, name, normalized_name) VALUES (?, 'Sarah J. Maas', 'sarah j maas')",
                           (author,))
        await conn.execute(
            "INSERT INTO series (id, title, normalized_title, author_id, edition_preference) VALUES (?, ?, ?, ?, ?)",
            (series, "A Court of Thorns and Roses", "a court of thorns and roses", author, preference))
        for b in books:
            book_id = str(uuid.uuid4())
            ids[b["key"]] = book_id
            await conn.execute(
                """
                INSERT INTO books (id, series_id, author_id, title, normalized_title, sequence, sequence_num,
                    edition_type, source_provider, ownership_status, release_status)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (book_id, series, author, b["title"], normalize_text(b["title"]) + " " + b["key"],
                 str(b.get("seq", 1)), float(b.get("seq", 1)), b.get("edition", "standard"),
                 "abs" if b.get("status") == "owned" else "audible", b.get("status", "missing"),
                 b.get("release", "released")),
            )
        await conn.commit()
    return db, ids


async def _missing(db: Path) -> set[str]:
    async with open_db(db) as conn:
        await refresh_edition_coverage(conn)
        await conn.commit()
        cursor = await conn.execute("SELECT id FROM v_missing_books")
        found = {r["id"] for r in await cursor.fetchall()}
        await cursor.close()
    return found


STANDARD = {"key": "std", "title": "A Court of Thorns and Roses"}


async def test_full_dramatized_copy_counts_as_owned(tmp_path: Path) -> None:
    db, ids = await _library(tmp_path, [
        STANDARD,
        {"key": "ga", "title": "A Court of Thorns and Roses (Dramatized Adaptation)", "edition": "dramatized",
         "status": "owned"},
    ])
    assert ids["std"] not in await _missing(db)


async def test_split_dramatized_edition_needs_every_part(tmp_path: Path) -> None:
    db, ids = await _library(tmp_path, [
        STANDARD,
        {"key": "p1", "title": "A Court of Thorns and Roses (Part 1 of 2) (Dramatized Adaptation)",
         "edition": "dramatized", "status": "owned"},
    ])
    assert ids["std"] in await _missing(db)  # "of 2": part 2 is not owned (not even listed yet)
    async with open_db(db) as conn:
        await conn.execute(
            "INSERT INTO books (id, series_id, author_id, title, normalized_title, sequence, sequence_num, "
            "edition_type, source_provider, ownership_status) SELECT ?, series_id, author_id, "
            "'A Court of Thorns and Roses (Part 2 of 2) (Dramatized Adaptation)', 'acotar p2', '1', 1.0, "
            "'dramatized', 'abs', 'owned' FROM books WHERE id = ?", (str(uuid.uuid4()), ids["p1"]))
        await conn.commit()
    assert ids["std"] not in await _missing(db)


async def test_known_unowned_part_keeps_the_book_missing(tmp_path: Path) -> None:
    db, ids = await _library(tmp_path, [
        STANDARD,
        {"key": "p1", "title": "A Court of Thorns and Roses, Part 1", "edition": "dramatized", "status": "owned"},
        {"key": "p2", "title": "A Court of Thorns and Roses, Part 2", "edition": "dramatized", "status": "ignored"},
        {"key": "p3", "title": "A Court of Thorns and Roses, Part 3", "edition": "dramatized", "release": "upcoming"},
    ])
    assert ids["std"] in await _missing(db)


async def test_same_series_position_matches_a_differently_titled_copy(tmp_path: Path) -> None:
    db, ids = await _library(tmp_path, [
        STANDARD,
        {"key": "ga", "title": "ACOTAR: GraphicAudio", "edition": "dramatized", "status": "owned"},
        {"key": "std2", "title": "A Court of Mist and Fury", "seq": 2},
    ])
    missing = await _missing(db)
    assert ids["std"] not in missing and ids["std2"] in missing


async def test_series_wanting_both_editions_hides_nothing(tmp_path: Path) -> None:
    db, ids = await _library(tmp_path, [
        STANDARD,
        {"key": "ga", "title": "A Court of Thorns and Roses (Dramatized Adaptation)", "edition": "dramatized",
         "status": "owned"},
    ], preference="both")
    assert ids["std"] in await _missing(db)


async def test_owned_standard_covers_the_dramatized_edition(tmp_path: Path) -> None:
    db, ids = await _library(tmp_path, [
        {"key": "std", "title": "A Court of Thorns and Roses", "status": "owned"},
        {"key": "ga", "title": "A Court of Thorns and Roses (1 of 2) [Dramatized Adaptation]", "edition": "dramatized"},
    ], preference="dramatized")
    assert ids["ga"] not in await _missing(db)
