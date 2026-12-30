"""A library item given another book's details, then corrected in Audiobookshelf (live, December 28, 2026).

The sync followed the new title but kept the old number and ASIN, so the book stayed listed as missing too.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from backend.config import Settings
from backend.db import open_db
from backend.matcher import SeriesInfo, reconcile_owned_duplicates
from backend.sync_abs import _number_in_series
from tests.test_phase1_5 import FakeABS, abs_settings, memberships, sync
from tests.test_session3 import rows

FEIST = ("aut_f", "Raymond E. Feist")
MASTER_ASIN, SILVERTHORN_ASIN, SILVERTHORN_US = "B076H99ZPQ", "B00G04939O", "B076XPY8JW"


async def execute(cfg: Settings, sql: str, params: tuple[Any, ...] = ()) -> None:
    async with open_db(cfg.db_path) as conn:
        await conn.execute(sql, params)
        await conn.commit()


async def add_upstream(cfg: Settings, book_id: str, title: str, seq: str, series: str, asin: str,
                       status: str = "missing") -> None:
    await execute(
        cfg,
        "INSERT INTO books (id, series_id, author_id, title, normalized_title, sequence, sequence_num, asin, "
        "source_provider, ownership_status) SELECT ?, id, author_id, ?, lower(?), ?, ?, ?, 'audible', ? "
        "FROM series WHERE title = ?", (book_id, title, title, seq, float(seq), asin, status, series))


async def owned(cfg: Settings, item_id: str) -> dict[str, Any]:
    return dict((await rows(cfg.db_path, "SELECT * FROM books WHERE abs_item_id = ?", (item_id,)))[0])


async def mislabelled(tmp_path: Path) -> tuple[Settings, FakeABS]:
    """Silverthorn stored with the number, ASIN and Audible details of Magician: Master."""
    cfg, fake = abs_settings(tmp_path), FakeABS()
    fake.add("li1", "Magician: Master", FEIST, [("ser_r", "Riftwar Saga", "2")], asin=MASTER_ASIN)
    await sync(cfg, fake)
    await execute(cfg, "UPDATE books SET alt_asins_json = ?, hardcover_book_id = 7, release_date = '1982-01-01', "
                       "runtime_minutes = 5 WHERE abs_item_id = 'li1'", (json.dumps(["B0ALTMASTR"]),))
    await add_upstream(cfg, "up3", "Silverthorn", "3", "Riftwar Saga", SILVERTHORN_US)
    return cfg, fake


async def check_silverthorn(cfg: Settings) -> None:
    book = await owned(cfg, "li1")
    assert (book["title"], book["sequence"], book["sequence_num"], book["asin"]) == (
        "Silverthorn", "3", 3.0, SILVERTHORN_ASIN)
    assert json.loads(book["alt_asins_json"]) == [SILVERTHORN_US]
    assert (book["hardcover_book_id"], book["release_date"], book["runtime_minutes"]) == (None, None, None)
    assert await memberships(cfg, "Silverthorn") == [("Riftwar Saga", 3.0, 1, "primary")]
    assert not await rows(cfg.db_path, "SELECT 1 FROM v_missing_books")


async def test_number_and_asin_corrected_in_abs(tmp_path: Path) -> None:
    cfg, fake = await mislabelled(tmp_path)
    fake.add("li1", "Silverthorn", FEIST, [("ser_r", "Riftwar Saga", "3")], asin=SILVERTHORN_ASIN)
    await sync(cfg, fake)
    await check_silverthorn(cfg)
    await sync(cfg, fake)  # stable on a rerun
    await check_silverthorn(cfg)


async def test_a_correction_missed_by_an_earlier_sync_is_repaired(tmp_path: Path) -> None:
    """The live state: the title and the item list are already right, the number and ASIN are not."""
    cfg, fake = await mislabelled(tmp_path)
    await execute(cfg, "UPDATE books SET title = 'Silverthorn', normalized_title = 'silverthorn' WHERE abs_item_id = 'li1'")
    await execute(cfg, "UPDATE owned_items SET title = 'Silverthorn', sequence = '3', asin = ?", (SILVERTHORN_ASIN,))
    fake.add("li1", "Silverthorn", FEIST, [("ser_r", "Riftwar Saga", "3")], asin=SILVERTHORN_ASIN)
    await sync(cfg, fake)
    await check_silverthorn(cfg)


async def test_wrong_number_in_a_second_series_goes_too(tmp_path: Path) -> None:
    """A Kingdom Besieged: right ASIN, #2 instead of #1, and a Riftwar Cycle number taken from Audible's
    listing of A Crown Imperilled."""
    cfg, fake = abs_settings(tmp_path), FakeABS()
    fake.add("li0", "Magician", FEIST, [("ser_c", "Riftwar Cycle", "1")])
    fake.add("li1", "A Kingdom Besieged", FEIST, [("ser_k", "Chaoswar Saga", "2")], asin="B004Q7C308")
    await sync(cfg, fake)
    await execute(cfg, "INSERT INTO book_series (book_id, series_id, sequence, sequence_num, is_primary, source) "
                       "SELECT b.id, s.id, '29', 29.0, 0, 'provider' FROM books b, series s "
                       "WHERE b.abs_item_id = 'li1' AND s.title = 'Riftwar Cycle'")
    fake.add("li1", "A Kingdom Besieged", FEIST, [("ser_k", "Chaoswar Saga", "1"), ("ser_c", "Riftwar Cycle", "28")],
             asin="B004Q7C308")
    await sync(cfg, fake)
    assert await memberships(cfg, "A Kingdom Besieged") == [("Chaoswar Saga", 1.0, 1, "primary"),
                                                            ("Riftwar Cycle", 28.0, 0, "abs")]
    assert (await owned(cfg, "li1"))["asin"] == "B004Q7C308"


@pytest.mark.parametrize("status", ["missing", "pending_ingest", "ignored", "owned_via_omnibus", "owned"])
async def test_the_missing_copy_holding_the_corrected_asin_joins(tmp_path: Path, status: str) -> None:
    """Only the ASIN is corrected, and the missing copy goes by another title."""
    cfg, fake = abs_settings(tmp_path), FakeABS()
    fake.add("li1", "Silverthorn", FEIST, [("ser_r", "Riftwar Saga", "3")], asin=MASTER_ASIN)
    await sync(cfg, fake)
    await add_upstream(cfg, "up3", "Silverthorn (Unabridged)", "3", "Riftwar Saga", SILVERTHORN_ASIN, status)
    fake.add("li1", "Silverthorn", FEIST, [("ser_r", "Riftwar Saga", "3")], asin=SILVERTHORN_ASIN)
    await sync(cfg, fake)
    assert [(b["asin"], b["abs_item_id"], b["alt_asins_json"])
            for b in await rows(cfg.db_path, "SELECT * FROM books")] == [(SILVERTHORN_ASIN, "li1", None)]


async def test_two_items_with_swapped_details_are_both_put_right(tmp_path: Path) -> None:
    cfg, fake = abs_settings(tmp_path), FakeABS()
    one, two = ("One", "1", "B000000001"), ("Two", "2", "B000000002")

    def shelve(first: tuple[str, str, str], second: tuple[str, str, str]) -> None:
        for item, (title, seq, asin) in (("li1", first), ("li2", second)):
            fake.add(item, title, FEIST, [("ser_r", "Riftwar Saga", seq)], asin=asin)

    shelve(two, one)
    await sync(cfg, fake)
    shelve(one, two)
    for _ in range(3):  # each blocks the other's title and number at first
        await sync(cfg, fake)
    for item, want in (("li1", one), ("li2", two)):
        book = await owned(cfg, item)
        assert (book["title"], book["sequence"], book["asin"]) == want


async def test_what_the_tracker_worked_out_itself_is_kept(tmp_path: Path) -> None:
    """No correction: an ASIN other than the item's, a number set by hand, a number ABS doesn't have, and a
    number in a second ABS series are left alone."""
    cfg, fake = abs_settings(tmp_path), FakeABS()
    fake.add("li1", "Silverthorn", FEIST, [("ser_r", "Riftwar Saga", "3")], asin=SILVERTHORN_ASIN)
    fake.add("li2", "By Hand", FEIST, [("ser_r", "Riftwar Saga", "5")])
    fake.add("li3", "Unnumbered", FEIST, [("ser_r", "Riftwar Saga", "")])
    await sync(cfg, fake)
    alts = json.dumps(["B0ALT00001"])
    await execute(cfg, "UPDATE books SET asin = ?, alt_asins_json = ? WHERE abs_item_id = 'li1'", (SILVERTHORN_US, alts))
    await execute(cfg, "UPDATE books SET manual_sequence = 6 WHERE abs_item_id = 'li2'")
    await execute(cfg, "UPDATE books SET sequence = '9', sequence_num = 9.0 WHERE abs_item_id = 'li3'")
    fake.add("li1", "Silverthorn", FEIST, [("ser_c", "Riftwar Cycle", "7"), ("ser_r", "Riftwar Saga", "3")],
             asin=SILVERTHORN_ASIN)
    fake.add("li2", "By Hand", FEIST, [("ser_r", "Riftwar Saga", "4")])
    await sync(cfg, fake)
    first = await owned(cfg, "li1")
    assert (first["sequence_num"], first["asin"], first["alt_asins_json"]) == (3.0, SILVERTHORN_US, alts)
    assert (await owned(cfg, "li2"))["manual_sequence"] == 6
    assert (await owned(cfg, "li3"))["sequence_num"] == 9.0


async def test_number_only_correction_keeps_the_other_editions_asin(tmp_path: Path) -> None:
    """The book is stored under the US ASIN and knows the item's UK one: a typo in the number says nothing
    about either."""
    cfg, fake = abs_settings(tmp_path), FakeABS()
    fake.add("li1", "Silverthorn", FEIST, [("ser_r", "Riftwar Saga", "2")], asin=SILVERTHORN_ASIN)
    await sync(cfg, fake)
    await execute(cfg, "UPDATE books SET asin = ?, alt_asins_json = ?, runtime_minutes = 5",
                  (SILVERTHORN_US, json.dumps(["B0ALTMASTR", SILVERTHORN_ASIN])))
    fake.add("li1", "Silverthorn", FEIST, [("ser_r", "Riftwar Saga", "3")], asin=SILVERTHORN_ASIN)
    await sync(cfg, fake)
    book = await owned(cfg, "li1")
    assert (book["sequence_num"], book["asin"], json.loads(book["alt_asins_json"]), book["runtime_minutes"]) == (
        3.0, SILVERTHORN_US, [SILVERTHORN_ASIN], 5)


class LiveABS(FakeABS):
    """Answers like the real server: the series list names a book's series and numbers only in one text."""

    def _meta(self, it: dict[str, Any]) -> dict[str, Any]:
        class Meta(dict[str, Any]):
            def pop(self, key: str, *default: Any) -> Any:  # FakeABS drops "series" from the item list itself
                return super().pop(key, None)

        meta = Meta(super()._meta(it))
        del meta["series"]
        return meta


async def test_number_read_from_the_item_when_the_series_list_has_none(tmp_path: Path) -> None:
    cfg, fake = abs_settings(tmp_path), LiveABS()
    fake.add("li1", "Silverthorn", FEIST, [("ser_r", "Riftwar Saga", "2")])
    await sync(cfg, fake)
    fake.add("li1", "Silverthorn", FEIST, [("ser_r", "Riftwar Saga", "3")])
    await sync(cfg, fake)
    assert (await owned(cfg, "li1"))["sequence_num"] == 3.0


async def test_two_items_sharing_an_asin_do_not_renumber_the_book_back_and_forth(tmp_path: Path) -> None:
    cfg, fake = abs_settings(tmp_path), FakeABS()
    fake.add("li1", "Kiss the Stars", FEIST, [("ser_r", "Falling Stars", "1")], asin="B000000001")
    fake.add("li2", "Shadow Heart", FEIST, [("ser_r", "Falling Stars", "2")], asin="B000000001")
    await sync(cfg, fake)
    await execute(cfg, "UPDATE books SET alt_asins_json = '[\"B0ALT00001\"]'")
    for _ in range(3):
        await sync(cfg, fake)
        books = await rows(cfg.db_path, "SELECT sequence_num, alt_asins_json FROM books")
        assert [tuple(dict(b).values()) for b in books] == [(1.0, '["B0ALT00001"]')]


@pytest.mark.parametrize("deleted_first", [True, False])
async def test_corrected_onto_a_book_whose_item_was_deleted(tmp_path: Path, deleted_first: bool) -> None:
    cfg, fake = abs_settings(tmp_path), FakeABS()
    fake.add("li1", "Magician: Master", FEIST, [("ser_r", "Riftwar Saga", "2")], asin=MASTER_ASIN)
    fake.add("li2", "Silverthorn", FEIST, [("ser_r", "Riftwar Saga", "3")], asin=SILVERTHORN_ASIN)
    await sync(cfg, fake)
    fake.items = [i for i in fake.items if i["id"] != "li2"]
    if deleted_first:
        await sync(cfg, fake)
    fake.add("li1", "Silverthorn", FEIST, [("ser_r", "Riftwar Saga", "3")], asin=SILVERTHORN_ASIN)
    for _ in range(1 if deleted_first else 2):
        await sync(cfg, fake)
    books = await rows(cfg.db_path, "SELECT title, sequence, asin, abs_item_id, ownership_status FROM books")
    assert [tuple(dict(b).values()) for b in books] == [("Silverthorn", "3", SILVERTHORN_ASIN, "li1", "owned")]


@pytest.mark.parametrize("status", ["owned_via_omnibus", "owned"])
async def test_corrected_onto_a_book_counted_through_a_box_set_or_by_hand(tmp_path: Path, status: str) -> None:
    cfg, fake = await mislabelled(tmp_path)
    await execute(cfg, "UPDATE books SET ownership_status = ? WHERE id = 'up3'", (status,))
    fake.add("li1", "Silverthorn", FEIST, [("ser_r", "Riftwar Saga", "3")], asin=SILVERTHORN_ASIN)
    await sync(cfg, fake)
    await check_silverthorn(cfg)
    assert len(await rows(cfg.db_path, "SELECT 1 FROM books")) == 1


async def test_removal_history_moves_to_the_book_that_takes_the_place(tmp_path: Path) -> None:
    cfg, fake = await mislabelled(tmp_path)
    await execute(cfg, "UPDATE books SET ownership_status = 'ignored' WHERE id = 'up3'")
    await execute(cfg, "INSERT INTO removal_requests (id, kind, book_id, status, requested_by) "
                       "VALUES ('r1', 'book', 'up3', 'removed', 'justin')")
    fake.add("li1", "Silverthorn", FEIST, [("ser_r", "Riftwar Saga", "3")], asin=SILVERTHORN_ASIN)
    await sync(cfg, fake)
    assert [r["book_id"] for r in await rows(cfg.db_path, "SELECT book_id FROM removal_requests")] == [
        (await owned(cfg, "li1"))["id"]]


async def test_switching_to_another_edition_of_the_same_book_keeps_its_details(tmp_path: Path) -> None:
    cfg, fake = abs_settings(tmp_path), FakeABS()
    series = [("ser_r", "Riftwar Saga", "3")]
    fake.add("li1", "Silverthorn", FEIST, series, asin=SILVERTHORN_ASIN)
    await sync(cfg, fake)
    await execute(cfg, "UPDATE books SET alt_asins_json = ?, runtime_minutes = 5", (json.dumps([SILVERTHORN_US]),))
    fake.add("li1", "Silverthorn", FEIST, series, asin=SILVERTHORN_US)
    await sync(cfg, fake)
    book = await owned(cfg, "li1")
    assert (book["asin"], json.loads(book["alt_asins_json"]), book["runtime_minutes"]) == (
        SILVERTHORN_US, [SILVERTHORN_ASIN], 5)


async def test_wrong_asin_taken_off_in_abs(tmp_path: Path) -> None:
    cfg, fake = await mislabelled(tmp_path)
    fake.add("li1", "Silverthorn", FEIST, [("ser_r", "Riftwar Saga", "3")])
    await sync(cfg, fake)
    book = await owned(cfg, "li1")
    assert (book["sequence_num"], book["asin"], book["alt_asins_json"]) == (3.0, SILVERTHORN_US, None)


async def test_number_corrected_in_a_main_series_that_abs_lists_second(tmp_path: Path) -> None:
    """A Kingdom Besieged as it was live after the first fix: Audiobookshelf lists Chaoswar Saga first, the
    tracker has the other series as its main one, with the number of another book."""
    cfg, fake = abs_settings(tmp_path), LiveABS()
    fake.add("li1", "A Kingdom Besieged", FEIST, [("ser_p", "Riftwar, Publication Order", "2")], asin="B004Q7C308")
    fake.add("li2", "A Crown Imperiled", FEIST, [("ser_k", "Chaoswar Saga", "2"),
                                                 ("ser_p", "Riftwar, Publication Order", "29")])
    await sync(cfg, fake)
    await add_upstream(cfg, "up1", "A Kingdom Besieged", "1", "Chaoswar Saga", "B004V9FE2A")
    await execute(cfg, "INSERT INTO book_series (book_id, series_id, sequence, sequence_num, is_primary, source) "
                       "SELECT 'up1', id, '28', 28.0, 0, 'provider' FROM series WHERE title LIKE 'Riftwar%'")
    fake.add("li1", "A Kingdom Besieged", FEIST, [("ser_k", "Chaoswar Saga", "1"),
                                                  ("ser_p", "Riftwar, Publication Order", "28")], asin="B004Q7C308")
    await sync(cfg, fake)
    assert (await owned(cfg, "li1"))["sequence_num"] == 28.0
    assert await memberships(cfg, "A Crown Imperiled") == [("Chaoswar Saga", 2.0, 1, "primary"),
                                                           ("Riftwar, Publication Order", 29.0, 0, "abs")]

    # The next catalog sync joins the copy listed as missing.
    async with open_db(cfg.db_path) as conn:
        cursor = await conn.execute("SELECT * FROM series WHERE title LIKE 'Riftwar%'")
        row = await cursor.fetchone()
        await reconcile_owned_duplicates(
            conn, SeriesInfo(row["id"], row["title"], row["author_id"], "full_series", "standard", False), {})
        await conn.commit()
    assert await memberships(cfg, "A Kingdom Besieged") == [("Riftwar, Publication Order", 28.0, 1, "primary"),
                                                            ("Chaoswar Saga", 1.0, 0, "abs")]
    assert not await rows(cfg.db_path, "SELECT 1 FROM v_missing_books")


@pytest.mark.parametrize(("text", "title", "number"), [
    ("The Highlands #1, The Highlands Series #2", "The Highlands", "1"),
    ("The Highlands #1, The Highlands Series #2", "The Highlands Series", "2"),
    ("The Wild, Wicked Highlanders Series #1", "The Wild, Wicked Highlanders Series", "1"),
    ("Star Wars: Legends, Thrawn - Legends #3", "Star Wars: Legends", None),
    ("Saga #1-3, Other #0.5", "Saga", "1-3"),
    ("Saga #1-3, Other #0.5", "Other", "0.5"),
    ("", "Saga", None),
    ("Star Wars, Legends #3, Legends", "Legends", None),
    ("Star Wars, Legends #3, Legends #1", "Legends", None),
    ("Star Wars, Legends #3, Legends #1", "Star Wars, Legends", "3"),
])
def test_number_in_series(text: str, title: str, number: str | None) -> None:
    assert _number_in_series(text, title) == number


@pytest.mark.parametrize(("asins", "second", "cycle"), [
    (("B000000001", "B000000001"), ("Five", "2", "7"), None),  # another book with this one's ASIN by mistake
    (("B000000001", None), ("One", "1", "7"), None),  # a copy with a wrong number and no ASIN
    (("B000000001", "B000000001"), ("One", "1", "5"), 5.0),  # a plain second copy
])
async def test_two_items_on_one_book(
    tmp_path: Path, asins: tuple[str | None, str | None], second: tuple[str, str, str], cycle: float | None
) -> None:
    """Numbers in another series count when the items agree on them."""
    cfg, fake = abs_settings(tmp_path), LiveABS()
    title, saga_number, cycle_number = second
    fake.add("li1", "One", FEIST, [("ser_s", "Saga", "1"), ("ser_c", "Cycle", "5")], asin=asins[0])
    fake.add("li2", title, FEIST, [("ser_s", "Saga", saga_number), ("ser_c", "Cycle", cycle_number)], asin=asins[1])
    for _ in range(3):
        await sync(cfg, fake)
        links = await rows(cfg.db_path, "SELECT s.title, bs.sequence_num FROM book_series bs "
                                        "JOIN series s ON s.id = bs.series_id ORDER BY s.title")
        assert [(link["title"], link["sequence_num"]) for link in links] == [("Cycle", cycle), ("Saga", 1.0)]
