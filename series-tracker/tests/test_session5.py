"""Offline tests for Session 5: what the web UI needs from the API."""

from __future__ import annotations

from pathlib import Path

from backend.db import open_db
from backend.edition_coverage import refresh_edition_coverage
from tests.test_session4 import Upstream, make_client, make_settings, seeded


async def test_book_lists_say_when_another_edition_covers_the_book(tmp_path: Path) -> None:
    """The series drawer shows "Owned (other edition)" from covered_by_edition."""
    cfg = make_settings(tmp_path)
    ids = await seeded(cfg)
    async with open_db(cfg.db_path) as conn:
        cur = await conn.execute("SELECT id, author_id, series_id FROM books WHERE sequence = '3'")
        book = dict(await cur.fetchone())
        await cur.close()
        await conn.execute(
            "INSERT INTO books (id, series_id, author_id, title, normalized_title, sequence, sequence_num, edition_type, "
            "source_provider, ownership_status) VALUES ('drama-3', ?, ?, 'The Gate of the Feral Gods [Dramatized Adaptation]', "
            "'the gate of the feral gods dramatized adaptation', '3', 3, 'dramatized', 'audible', 'owned')",
            (book["series_id"], book["author_id"]),
        )
        await refresh_edition_coverage(conn)
        await conn.commit()
    _, client = await make_client(cfg, Upstream())
    async with client:
        detail = (await client.get(f"/api/series/{ids['series']}")).json()
        missing = (await client.get("/api/books/missing")).json()
    by_id = {b["id"]: b for b in detail["books"]}
    assert by_id[book["id"]]["covered_by_edition"] == 1 and by_id[book["id"]]["wanted"] == 0
    assert all("covered_by_edition" in b for b in missing)
    assert book["id"] not in {b["id"] for b in missing}
