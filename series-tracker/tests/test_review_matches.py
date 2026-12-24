"""The 43 "unsure" books of December 24, 2026, from the live tracker: the matcher settles what it
can and only asks when the library really has another title at that number."""

from __future__ import annotations

import uuid
from pathlib import Path

import pytest

from backend.config import Settings
from backend.db import init_db, open_db
from backend.matcher import (
    MatchContext, SeriesInfo, apply_omnibus_ownership, mark_title_box_sets, reconcile_owned_duplicates,
    same_book_at_number, settle_reviews, title_box_range, upsert_upstream_book,
)
from backend.normalize import normalize_text, parse_sequence
from backend.providers.models import ProviderBook
from tests.test_session3 import TODAY

# series, author, owned [(title, seq)], waiting [(title, seq, outcome)], other missing [(title, seq)]
# outcome: owned (folded into the owned copy) | box (inside an owned box set) | missing | dup | hidden | ask
LIVE = [
    ("A 4X Strategy LitRPG Series: Warlords of the Circle Sea", "Ember Lane",
     [("Dragon's Mist: A 4X Strategy LitRPG Series", "1")],
     [("Warlords of the Circle Sea Box Set: Books 1 to 3", "1-3", "hidden")],
     [("Warlords of the Circle Sea Omnibus", "1-5")]),
    ("Blood and Ruin Series", "Rumer Hale", [("The Complete Blood and Ruin Trilogy", "1")],
     [("Blood and Ruin", "1", "box")], [("Blood and Ruin Two", "2")]),
    ("Chrysalis", "RinoZ", [("Chrysalis, Books 1-3", "1")], [("Chrysalis: The Antventure Begins", "1", "box")], []),
    ("Dirty Broken Savages", "Eva Ashwood", [("Dirty Broken Savages: Complete Series", "1")],
     [("Kings of Chaos: A Dark Reverse Harem Romance", "1", "box")], []),
    ("First Fist", "TJ Reynolds", [("Seventh Bridge to the Heavens: Remastered Edition", "1")],
     [("First Fist", "1", "owned")], []),
    ("Forbidden Desires", "Kendall Ryan", [("Forbidden Desires: The Complete Series", "1")],
     [("Dirty Little Secret", "1", "box")], []),
    ("Kushiel's Legacy Universe", "Jacqueline Carey", [("Kushiel's Dart", "1")],
     [("Kushiel's Mercy", None, "missing"), ("Kushiel's Scion", None, "missing"), ("Kushiel's Avatar", "3", "missing")],
     [("Kushiel's Chosen: Kushiel's Legacy Book 2", "3"), ("Kushiel's Justice", None)]),
    ("Lensman", "Edward Elmer Smith", [("The Vortex Blaster", "7")], [("Masters of the Vortex", "7", "ask")], []),
    ("Mage Errant", "John Bierce", [("Mage Errant: Publisher's Pack", "1")], [("Into the Labyrinth", "1", "box")], []),
    ("Pern Novels [publication order]", "Anne McCaffrey", [("The Renegades of Pern", "10"), ("Dragonseye", "13")],
     [("The Renegades", "10", "owned"), ("Red Star Rising", "13", "ask")], []),
    ("Peter Pan", "J. M. Barrie", [("Peter Pan", "2")],
     [("10 Classic Fantasy Works", "2", "ask"),
      ("Alison Larkin Presents: Great Classic Adoptee Stories", "2", "ask"),
      ("Fireside Reading of Peter Pan", "2", "owned"), ("J. M. Barrie\u2019s Peter Pan", "2", "owned"),
      ("J.M Barrie\u2019s Classics Collection", "2", "ask"), ("Peter Pan, with eBook", "2", "owned"),
      ("The Story of Peter Pan", "2", "owned")], []),
    ("River of Fate", "David North", [("River of Fate Omnibus, Books 1-3", "1")],
     [("River of Fate: The Jade Scripture", "1", "box")], []),
    ("Six Tudor Queens", "Alison Weir",
     [("Anne Boleyn", "2"), ("Jane Seymour", "3"), ("Anna of Kleve, the Princess in the Portrait", "4")],
     [("Six Tudor Queens: Anne Boleyn, A King's Obsession", "2", "owned"),
      ("Six Tudor Queens: Jane Seymour, The Haunted Queen", "3", "owned"),
      ("Six Tudor Queens: Anna of Kleve, Queen of Secrets", "4", "owned"),
      ("Katheryn Howard, the Scandalous Queen", "5", "dup")],
     [("Six Tudor Queens: Katheryn Howard, The Tainted Queen", "5")]),
    ("Song of the Shattered Sands", "Bradley P. Beaulieu", [("Twelve Kings in Sharakhai", "1")],
     [("Twelve Kings", "1", "owned")], []),
    ("Spine Ridge University", "Clarissa Wild", [("Evil Boys", None), ("Sick Boys", None), ("Vile Boys", None)],
     [("Boys Who Taint (Spine Ridge University)", None, "missing")], [("Boys Who Crave", None), ("Boys Who Hunt", None)]),
    ("Star Wars: Legends", "Timothy Zahn", [("Star Wars: Heir to the Empire", "1")],
     [("Clones", None, "missing"), ("Dark Forces: Soldier for the Empire", None, "missing"),
      ("Prophets of the Dark Side", None, "missing"), ("The Rising Force", None, "missing")],
     [("Return of the Dark Side", None), ("The Unifying Force", None)]),
    ("The Dark Tower", "Stephen King",
     [("Dark Tower I", "1"), ("Dark Tower II", "2"), ("Dark Tower III", "3"), ("Dark Tower IV", "4")],
     [("The Gunslinger", "1", "owned"), ("The Drawing of the Three", "2", "owned"),
      ("The Waste Lands", "3", "owned"), ("Wizard and Glass", "4", "owned")], []),
    ("The Elementalist", "Cailan Wilkinson", [("Everworld, Books 1-3", "1")], [("Darkfire", "1", "box")], []),
    ("The Great Courses: Ancient History", "Bob Brier", [("The History of Ancient Egypt", None)],
     [("Cities of the Ancient World", None, "missing"), ("The History of Ancient Rome", None, "missing"),
      ("The Joy of Ancient History", None, "missing")], []),
    ("The Inheritance Cycle", "Christopher Paolini", [("Eragon", "1")],
     [("Eragon: The Inheritance Cycle, Book 1 - Part 2", "1", "owned")], []),
    ("The Lord of the Rings", "J.R.R. Tolkien", [("The Fellowship of the Ring", "1")],
     [("The Lord of the Rings", "1", "owned")], []),
    ("The Story of the World", "Susan Wise Bauer",
     [("The History of the Ancient World", None), ("The History of the Medieval World", None)],
     [("The History of the Renaissance World", None, "missing")], []),
    ("The Witcher", "Andrzej Sapkowski", [("The Tower of Swallows", "4")],
     [("The Tower of the Swallow", "4", "owned")], []),
]
WAITING = sum(len(case[3]) for case in LIVE)


async def _load(conn, case):
    title, author, owned, waiting, missing = case
    await conn.execute("INSERT INTO authors (id, name, normalized_name) VALUES ('a', ?, ?)", (author, normalize_text(author)))
    await conn.execute("INSERT INTO series (id, title, normalized_title, author_id) VALUES ('s', ?, ?, 'a')",
                       (title, normalize_text(title)))
    ids = {}
    for name, seq, provider, status, confidence in (
        *((t, q, "abs", "owned", "exact") for t, q in owned),
        *((t, q, "audible", "missing", "exact") for t, q in missing),
        *((t, q, "audible", "missing", "needs_review") for t, q, _ in waiting),
    ):
        num, omni, start, end = parse_sequence(seq)
        ids[name] = str(uuid.uuid4())
        await conn.execute(
            "INSERT INTO books (id, series_id, author_id, title, normalized_title, sequence, sequence_num, is_omnibus, "
            "omnibus_start, omnibus_end, asin, source_provider, ownership_status, match_confidence) "
            "VALUES (?, 's', 'a', ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (ids[name], name, normalize_text(name), seq, num, int(omni), start, end, f"ASIN-{name}"[:60], provider,
             status, confidence))
    return ids, SeriesInfo("s", title, "a", "full_series", "standard", False)


async def _get(conn, book_id):
    cur = await conn.execute("SELECT b.*, b.id IN (SELECT id FROM v_missing_books) AS wanted FROM books b WHERE id = ?", (book_id,))
    return await cur.fetchone()


def _check(name, outcome, row):
    if outcome in ("owned", "dup"):
        assert row is None, name
    elif outcome == "box":
        assert row["ownership_status"] == "owned_via_omnibus", name
    elif outcome == "ask":
        assert row["match_confidence"] == "needs_review" and not row["wanted"], name
    else:
        assert row["match_confidence"] == "exact" and row["wanted"] == (outcome == "missing"), name


def test_the_fixture_has_all_43() -> None:
    assert WAITING == 43
    assert sum(o == "ask" for case in LIVE for *_, o in case[3]) == 5


@pytest.mark.parametrize("case", LIVE, ids=[c[0] for c in LIVE])
async def test_waiting_books_settle_on_the_next_sync(tmp_path: Path, case) -> None:
    db = tmp_path / "t.db"
    await init_db(db)
    async with open_db(db) as conn:
        ids, info = await _load(conn, case)
        for _ in range(2):  # a second sync changes nothing
            await mark_title_box_sets(conn, "s")
            await reconcile_owned_duplicates(conn, info, {})
            await apply_omnibus_ownership(conn, "s")
            await settle_reviews(conn, info)
            for name, _seq, outcome in case[3]:
                _check(name, outcome, await _get(conn, ids[name]))
        for name, _seq in case[2]:
            assert (await _get(conn, ids[name]))["ownership_status"] == "owned", name


@pytest.mark.parametrize("case", LIVE, ids=[c[0] for c in LIVE])
async def test_a_fresh_library_reaches_the_same_answers(tmp_path: Path, case) -> None:
    db = tmp_path / "t.db"
    await init_db(db)
    async with open_db(db) as conn:
        _, info = await _load(conn, (case[0], case[1], case[2], [], case[4]))
        ctx = MatchContext(today=TODAY)
        await mark_title_box_sets(conn, "s")
        for name, seq, _outcome in case[3]:
            await upsert_upstream_book(conn, info, ProviderBook(title=name, authors=[case[1]], asin=f"X-{name}"[:60],
                                                                source_provider="audible"), seq, ctx)
        await apply_omnibus_ownership(conn, "s")
        for name, _seq, outcome in case[3]:
            cur = await conn.execute("SELECT id FROM books WHERE asin = ?", (f"X-{name}"[:60],))
            row = await cur.fetchone()
            _check(name, outcome, await _get(conn, row["id"]) if row else None)


def test_same_book_at_number_stays_careful() -> None:
    def same(a, b, series="Dune", n=1.0, author="Frank Herbert"):
        return same_book_at_number(a, b, series, n, author)

    assert not same("Dune", "Dune Messiah")
    assert not same("Dune", "Children of Dune")
    assert not same("The Lost Metal", "The Bands of Mourning", "Mistborn", 7)
    assert not same("The Gunslinger", "Dark Tower II", "The Dark Tower", 1)
    assert not same("Kushiel's Avatar", "Kushiel's Chosen", "Ph\u00e8dre Trilogy", 3)


def test_title_box_range() -> None:
    assert title_box_range("Chrysalis, Books 1-3", 1) == (1, 3)
    assert title_box_range("Box Set: Books 4 to 6", 2) == (4, 6)
    assert title_box_range("The Complete Blood and Ruin Trilogy", 1) == (1, 3)
    assert title_box_range("Mage Errant: Publisher\u2019s Pack", 1) == (1, 1)
    assert title_box_range("Forbidden Desires: The Complete Series", 1) == (1, 1)
    assert title_box_range("The Complete Series, Book 2", 2) is None
    assert title_box_range("The Fellowship of the Ring", 1) is None
    assert title_box_range("The Thrawn Trilogy, Book 2", 2) is None
