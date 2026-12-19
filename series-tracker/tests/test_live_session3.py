"""Live validation set for Session 3 (PLAN_V3): real catalogues, scratch database.

Run with RUN_LIVE_PROVIDER_TESTS=1 python -m pytest tests/test_live_session3.py -v
Owned books are seeded by title only (no ASIN), so this also exercises series discovery by search.
"""

from __future__ import annotations

import os
import uuid
from datetime import date
from pathlib import Path

import pytest

from backend.catalog_sync import sync_catalog
from backend.config import get_settings
from backend.db import init_db, open_db
from backend.normalize import normalize_text, parse_sequence

pytestmark = [
    pytest.mark.live,
    pytest.mark.skipif(os.environ.get("RUN_LIVE_PROVIDER_TESTS") != "1", reason="set RUN_LIVE_PROVIDER_TESTS=1"),
]


async def _seed(db: Path, author: str, series: str, owned: list[tuple[str, str]], **cols: object) -> str:
    await init_db(db)
    series_id = str(uuid.uuid4())
    async with open_db(db) as conn:
        # Reuse the author when two series share one (Sanderson: Stormlight and Mistborn).
        await conn.execute("INSERT OR IGNORE INTO authors (id, name, normalized_name) VALUES (?, ?, ?)",
                           (str(uuid.uuid4()), author, normalize_text(author)))
        cursor = await conn.execute("SELECT id FROM authors WHERE normalized_name = ?", (normalize_text(author),))
        author_id = (await cursor.fetchone())["id"]
        await cursor.close()
        extra = {"id": series_id, "title": series, "normalized_title": normalize_text(series), "author_id": author_id, **cols}
        await conn.execute(f"INSERT INTO series ({', '.join(extra)}) VALUES ({', '.join('?' for _ in extra)})",
                           tuple(extra.values()))
        for title, seq in owned:
            seq_num, omni, start, end = parse_sequence(seq)
            await conn.execute(
                """INSERT INTO books (id, series_id, author_id, title, normalized_title, sequence, sequence_num,
                       is_omnibus, omnibus_start, omnibus_end, source_provider, ownership_status, abs_item_id)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'abs', 'owned', ?)""",
                (str(uuid.uuid4()), series_id, author_id, title, normalize_text(title), seq, seq_num, int(omni),
                 start, end, str(uuid.uuid4())),
            )
        await conn.commit()
    return series_id


async def _q(db: Path, sql: str, params: tuple = ()) -> list[dict]:
    async with open_db(db) as conn:
        cursor = await conn.execute(sql, params)
        rows = [dict(r) for r in await cursor.fetchall()]
        await cursor.close()
    return rows


async def test_validation_set(tmp_path: Path) -> None:
    db = tmp_path / "live.db"
    cfg = get_settings()
    ids = {
        "dcc": await _seed(db, "Matt Dinniman", "Dungeon Crawler Carl", [("Dungeon Crawler Carl", "1")]),
        "storm": await _seed(db, "Brandon Sanderson", "The Stormlight Archive", [("The Way of Kings", "1")]),
        "mol": await _seed(db, "Domagoj Kurmaic", "Mother of Learning", [("Mother of Learning", "1")]),
        "he": await _seed(db, "Dakota Krout", "The Completionist Chronicles", [("Ritualist", "1")]),
        "mistborn": await _seed(db, "Brandon Sanderson", "Mistborn", [("Mistborn Trilogy", "1-3")]),
    }
    result = await sync_catalog(db_path=db, settings=cfg, series_ids=list(ids.values()), fetch_covers=False,
                                with_deals=False, today=date.today())
    print(result)
    assert result.series_failed == 0, result.errors

    for key, series_id in ids.items():
        series = (await _q(db, "SELECT * FROM series WHERE id = ?", (series_id,)))[0]
        books = await _q(db, "SELECT * FROM books WHERE series_id = ?", (series_id,))
        print(key, series["audible_series_asin"], len(books))
        assert series["audible_series_asin"], f"{key}: no Audible series found"
        assert len(books) >= 3, f"{key}: only {len(books)} books"
        owned = [b for b in books if b["ownership_status"] in ("owned", "owned_via_omnibus")]
        assert owned, f"{key}: owned book lost"
        # The seeded owned book must have been matched, not duplicated.
        assert sum(1 for b in books if parse_sequence(b["sequence"])[0] == 1.0 and b["edition_type"] == "standard"
                   and not b["is_omnibus"]) <= 1, f"{key}: duplicate #1"

    mistborn = await _q(db, "SELECT ownership_status FROM books WHERE series_id = ? AND sequence_num IN (1, 2, 3) "
                            "AND is_omnibus = 0 AND edition_type = 'standard'", (ids["mistborn"],))
    assert mistborn and all(b["ownership_status"] == "owned_via_omnibus" for b in mistborn)
