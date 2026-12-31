"""Library books that sit in the right series without a number (Missing list check, December 30, 2026):
24 owned books were listed as missing next to their own copy."""

from __future__ import annotations

from pathlib import Path

import pytest

from backend.db import init_db, open_db
from backend.matcher import (
    MatchContext,
    SeriesInfo,
    add_series_membership,
    apply_omnibus_ownership,
    names_unnumbered,
    reconcile_owned_duplicates,
    upsert_upstream_book,
)
from backend.providers.models import ProviderBook
from tests.test_abs_corrections import FEIST, add_upstream
from tests.test_abs_corrections import owned as owned_row
from tests.test_phase1_5 import FakeABS, abs_settings, sync
from tests.test_review_matches import _get, _load
from tests.test_session3 import TODAY, rows

# series, owned title, listing title, number, same book?
PAIRS = [
    ("The Belgariad", "Pawn of Prophecy", "Pawn of Prophecy", 1, True),
    ("Black Rose Auction", "03 Stolen Vows", "Stolen Vows", 3, True),
    ("Broken Bloodlines", "00.5 Born in Blood", "Born in Blood", 0.5, True),
    ("Familiars of the Phoenix Empire", "To Summon the Familiar",
     "To Summon the Familiar: Familiars of the Phoenix Empire, Book 1", 1, True),
    ("Themis Files", "3 Below", "3 Below", 3, True),
    ("Black Rose Auction", "02 Stolen Vows", "Stolen Vows", 3, False),
    ("Dungeon Heart", "Dungeon Heart", "Dungeon Heart: Tremors", 2, False),
    ("Dungeon Heart", "Dungeon Heart", "Dungeon Heart: Dungeon Heart, Book 2", 2, False),
    ("Dungeon Heart", "Dungeon Heart", "Dungeon Heart, Book 2", 2, False),
    ("Dungeon Heart", "Dungeon Heart", "Dungeon Heart, Book 1", 1, True),
    ("Dungeon Heart", "Dungeon Heart", "Dungeon Heart, Book 0", 0, False),
    ("Black Rose Auction", "03 Stolen Vows", "Stolen Vows, Book 3", 3, True),
    ("Saga", "Ascension: Saga", "Ascension, Book 2", 2, False),
    ("Saga", "Ascension, Book 2", "Ascension", 2, True),
    ("Riftwar", "Magician", "Magician: Apprentice", 1, False),
    ("Dune Chronicles", "Dune", "Dune: House Atreides", 3, False),
    ("Cruel Kings", "Fallen Angel", "Fallen Angels", 2, False),
    ("Spine Ridge University", "Boys Who Hunt", "Boys Who Taint", 2, False),
    ("Chrysalis", "Ascension 2", "Ascension", 1, False),
]
IDS = [f"{owned} / {listed}" for _, owned, listed, _, _ in PAIRS]


@pytest.mark.parametrize(("series", "owned", "listed", "number", "same"), PAIRS, ids=IDS)
async def test_owned_book_without_a_number(tmp_path: Path, series, owned, listed, number, same) -> None:
    assert names_unnumbered(owned, listed, series, number) is same
    seq = f"{number:g}"
    for fresh in (False, True):  # already listed as missing, or first seen now
        db = tmp_path / f"{fresh}.db"
        await init_db(db)
        async with open_db(db) as conn:
            ids, info = await _load(conn, (series, "Some Author", [(owned, None)], [], [] if fresh else [("up", seq)]))
            await conn.execute("UPDATE books SET asin = NULL WHERE id = ?", (ids[owned],))
            if not fresh:
                await conn.execute("UPDATE books SET title = ?, asin = 'X1' WHERE id = ?", (listed, ids["up"]))
                assert await reconcile_owned_duplicates(conn, info, {"X1": number}) == int(same)
            for _ in range(2):
                await upsert_upstream_book(
                    conn, info, ProviderBook(title=listed, authors=["Some Author"], asin="X1", source_provider="audible"),
                    seq, MatchContext(today=TODAY))
            cur = await conn.execute("SELECT count(*) FROM books")
            assert (await cur.fetchone())[0] == (1 if same else 2)
            row = await _get(conn, ids[owned])
            assert row["ownership_status"] == "owned"
            assert (row["asin"], row["sequence_num"]) == (("X1", number) if same else (None, None))


async def test_owned_book_listed_at_another_number_stays_apart(tmp_path: Path) -> None:
    db = tmp_path / "t.db"
    await init_db(db)
    async with open_db(db) as conn:
        ids, info = await _load(conn, ("Saga", "Some Author", [("Ascension", None)], [], [("up", "1")]))
        await conn.execute("UPDATE books SET asin = 'OWN' WHERE id = ?", (ids["Ascension"],))
        await conn.execute("UPDATE books SET title = 'Ascension', asin = 'X1' WHERE id = ?", (ids["up"],))
        assert await reconcile_owned_duplicates(conn, info, {"X1": 1.0, "OWN": 2.0}) == 0
        assert (await _get(conn, ids["up"]))["wanted"]


async def test_two_volumes_with_the_same_title_take_one_book(tmp_path: Path) -> None:
    db = tmp_path / "t.db"
    await init_db(db)
    async with open_db(db) as conn:
        ids, info = await _load(conn, ("Saga", "Some Author", [("Ascension", None)], [], [("b", "2"), ("a", "1")]))
        await conn.execute("UPDATE books SET asin = NULL WHERE id = ?", (ids["Ascension"],))
        await conn.execute("UPDATE books SET title = 'Ascension' WHERE source_provider <> 'abs'")
        assert await reconcile_owned_duplicates(conn, info, {}) == 1
        assert await _get(conn, ids["a"]) is None
        assert (await _get(conn, ids["b"]))["wanted"]


@pytest.mark.parametrize("asin", [None, "B0OTHERED1"])
async def test_library_syncs_before_and_after_keep_the_book_owned(tmp_path: Path, asin) -> None:
    """Audiobookshelf never gets the number, so its sync must not undo the match."""
    cfg, fake = abs_settings(tmp_path), FakeABS()
    fake.add("li1", "01 Magician", FEIST, [("ser_r", "Riftwar Saga", None)], asin=asin)
    await sync(cfg, fake)
    await add_upstream(cfg, "up1", "Magician", "1", "Riftwar Saga", "B0LISTED01")
    s = (await rows(cfg.db_path, "SELECT id, title, author_id FROM series"))[0]
    info = SeriesInfo(s["id"], s["title"], s["author_id"], "full_series", "standard", False)
    for _ in range(2):
        async with open_db(cfg.db_path) as conn:
            await reconcile_owned_duplicates(conn, info, {"B0LISTED01": 1.0})
            await upsert_upstream_book(
                conn, info, ProviderBook(title="Magician", authors=[FEIST[1]], asin="B0LISTED01",
                                         source_provider="audible"), "1", MatchContext(today=TODAY))
            await conn.commit()
        for _ in range(2):
            await sync(cfg, fake)
            assert len(await rows(cfg.db_path, "SELECT 1 FROM books")) == 1
            assert (await owned_row(cfg, "li1"))["ownership_status"] == "owned"
            assert not await rows(cfg.db_path, "SELECT 1 FROM v_missing_books")


@pytest.mark.parametrize(("title", "seq", "box"), [("Foo", "5", 0), ("Foo Box Set", "4-6", 1)])
async def test_the_number_counts_only_in_the_series_that_lists_it(tmp_path: Path, title, seq, box) -> None:
    """In two series without a number: #5 of the umbrella series is not #5 of the main one, and a set
    of the umbrella's 4 to 6 does not hold the main one's."""
    db = tmp_path / "t.db"
    await init_db(db)
    async with open_db(db) as conn:
        ids, info = await _load(conn, ("Umbrella", "Some Author", [], [], [("Umbrella Five", "5")] if box else []))
        await conn.execute("INSERT INTO series (id, title, normalized_title, author_id) VALUES ('p', 'Main', 'main', 'a')")
        await conn.execute(
            "INSERT INTO books (id, series_id, author_id, title, normalized_title, source_provider, ownership_status, "
            "is_omnibus) VALUES ('b', 'p', 'a', ?, lower(?), 'abs', 'owned', ?)", (title, title, box))
        await conn.execute(
            "INSERT INTO books (id, series_id, author_id, title, normalized_title, sequence, sequence_num, source_provider, "
            "ownership_status) VALUES ('m5', 'p', 'a', 'Main Five', 'main five', '5', 5, 'audible', 'missing')")
        await add_series_membership(conn, "b", "s", None, "abs")
        for _ in range(2):
            await upsert_upstream_book(conn, info, ProviderBook(title=title, authors=["Some Author"], asin="X1",
                                                                source_provider="audible"), seq, MatchContext(today=TODAY))
            await apply_omnibus_ownership(conn, "p")
            await apply_omnibus_ownership(conn, "s")
        cur = await conn.execute("SELECT series_id, sequence FROM book_series WHERE book_id = 'b' ORDER BY series_id")
        assert [tuple(r) for r in await cur.fetchall()] == [("p", None), ("s", seq)]
        assert (await _get(conn, "m5"))["ownership_status"] == "missing"
        if box:
            assert (await _get(conn, ids["Umbrella Five"]))["ownership_status"] == "owned_via_omnibus"
