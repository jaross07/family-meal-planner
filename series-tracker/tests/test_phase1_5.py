"""Phase 1.5 (December 20, 2026): the three Session 3 leftovers.

1. A book keeps its old series link when its main series changes, and the ABS sync follows a
   main series changed in ABS.
2. The ABS sync moves a book (and its series) to an author corrected in ABS.
3. A book whose main series is ignored is still wanted when another of its series is tracked.
"""

from __future__ import annotations

import uuid
from pathlib import Path
from typing import Any

import httpx
import pytest
from cryptography.fernet import Fernet

from backend.config import Settings
from backend.db import init_db, open_db
from backend.sync_abs import sync_abs_library
from tests.test_session3 import rows, seed, settings


class FakeABS:
    """A one-library ABS whose items and series the test can change between syncs."""

    def __init__(self) -> None:
        self.items: list[dict[str, Any]] = []

    def add(self, item_id: str, title: str, author: tuple[str, str], series: list[tuple[str, str, str]],
            asin: str | None = None) -> None:
        self.items = [i for i in self.items if i["id"] != item_id]
        self.items.append({"id": item_id, "title": title, "author": author, "series": series, "asin": asin})

    def _meta(self, it: dict[str, Any]) -> dict[str, Any]:
        return {"title": it["title"], "asin": it["asin"],
                "authors": [{"id": it["author"][0], "name": it["author"][1]}],
                "authorName": it["author"][1],
                "seriesName": ", ".join(f"{name} #{seq}" for _, name, seq in it["series"]),
                "series": [{"id": sid, "name": name, "sequence": seq} for sid, name, seq in it["series"]]}

    def __call__(self, request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if path.endswith("/items"):
            # Minified items carry seriesName but not the structured series list.
            results = []
            for it in self.items:
                meta = self._meta(it)
                meta.pop("series")
                results.append({"id": it["id"], "relPath": it["title"], "addedAt": 1, "media": {"metadata": meta}})
            return httpx.Response(200, json={"results": results, "total": len(results)})
        if path.endswith("/series"):
            by_series: dict[str, dict[str, Any]] = {}
            for it in self.items:
                for sid, name, _seq in it["series"]:
                    entry = by_series.setdefault(sid, {"id": sid, "name": name, "books": []})
                    entry["books"].append({"id": it["id"], "media": {"metadata": self._meta(it)}})
            results = list(by_series.values())
            return httpx.Response(200, json={"results": results, "total": len(results)})
        if path.endswith("/api/me"):
            return httpx.Response(200, json={"id": "usr", "username": "Justin", "mediaProgress": []})
        if path.endswith("/api/me/items-in-progress"):
            return httpx.Response(200, json={"libraryItems": []})
        return httpx.Response(404)


def abs_settings(tmp_path: Path) -> Settings:
    return Settings(_env_file=None, ABS_URL="https://abs.local", ABS_API_TOKEN="tok", ABS_LIBRARY_ID="lib",
                    SETTINGS_ENCRYPTION_KEY=Fernet.generate_key().decode(),
                    SQLITE_DB_PATH=str(tmp_path / "abs.db"))


async def sync(cfg: Settings, fake: FakeABS) -> None:
    await sync_abs_library(db_path=cfg.db_path, settings=cfg, transport=httpx.MockTransport(fake))


async def memberships(cfg: Settings, title: str) -> list[tuple[str, float | None, int, str]]:
    found = await rows(cfg.db_path, """
        SELECT s.title, bs.sequence_num, bs.is_primary, bs.source FROM book_series bs
        JOIN series s ON s.id = bs.series_id JOIN books b ON b.id = bs.book_id
        WHERE b.title = ? ORDER BY bs.is_primary DESC, s.title""", (title,))
    return [(m["title"], m["sequence_num"], m["is_primary"], m["source"]) for m in found]


# -- 1. main series changes -----------------------------------------------------------------------


async def test_abs_sync_follows_a_main_series_changed_in_abs(tmp_path: Path) -> None:
    cfg = abs_settings(tmp_path)
    fake = FakeABS()
    fake.add("li1", "The Book", ("aut1", "Ann Author"), [("ser_old", "Old Name Saga", "2")])
    await sync(cfg, fake)
    assert await memberships(cfg, "The Book") == [("Old Name Saga", 2.0, 1, "primary")]

    # Filed under a different series in ABS: the book moves, and the old link goes with ABS.
    fake.add("li1", "The Book", ("aut1", "Ann Author"), [("ser_new", "New Saga", "3")])
    await sync(cfg, fake)
    assert await memberships(cfg, "The Book") == [("New Saga", 3.0, 1, "primary")]
    book = (await rows(cfg.db_path, "SELECT sequence, sequence_num FROM books WHERE title = 'The Book'"))[0]
    assert (book["sequence"], book["sequence_num"]) == ("3", 3.0)


async def test_abs_sync_keeps_main_series_while_abs_still_lists_it(tmp_path: Path) -> None:
    cfg = abs_settings(tmp_path)
    fake = FakeABS()
    fake.add("li1", "Daughter", ("aut1", "Ray Feist"), [("ser_a", "Empire", "1")])
    await sync(cfg, fake)
    # Now in two series, the new one listed first: the main series stays, the new one is added.
    fake.add("li1", "Daughter", ("aut1", "Ray Feist"), [("ser_b", "Riftwar Cycle", "5"), ("ser_a", "Empire", "1")])
    await sync(cfg, fake)
    assert await memberships(cfg, "Daughter") == [("Empire", 1.0, 1, "primary"), ("Riftwar Cycle", 5.0, 0, "abs")]


async def test_series_less_abs_book_takes_the_series_abs_gives_it(tmp_path: Path) -> None:
    cfg = abs_settings(tmp_path)
    fake = FakeABS()
    fake.add("li1", "Lonely", ("aut1", "Ann Author"), [])
    await sync(cfg, fake)
    assert await memberships(cfg, "Lonely") == []
    fake.add("li1", "Lonely", ("aut1", "Ann Author"), [("ser_a", "Found Saga", "1")])
    await sync(cfg, fake)
    assert await memberships(cfg, "Lonely") == [("Found Saga", 1.0, 1, "primary")]


async def test_provider_book_keeps_old_series_link_through_an_abs_sync(tmp_path: Path) -> None:
    """A provider's book whose main series changes keeps the old link (source 'provider'), and the
    ABS rebuild of 'abs' memberships leaves it alone."""
    cfg = abs_settings(tmp_path)
    fake = FakeABS()
    fake.add("li1", "Owned One", ("aut1", "Ann Author"), [("ser_a", "Saga", "1")])
    await sync(cfg, fake)
    async with open_db(cfg.db_path) as conn:
        cur = await conn.execute("SELECT id FROM authors")
        author_id = (await cur.fetchone())["id"]
        await conn.execute("INSERT INTO series (id, title, normalized_title, author_id) VALUES "
                           "('s_up', 'Audible Saga', 'audible saga', ?), ('s_up2', 'Omnibus Order', 'omnibus order', ?)",
                           (author_id, author_id))
        await conn.execute(
            "INSERT INTO books (id, series_id, author_id, title, normalized_title, sequence, sequence_num, asin, "
            "source_provider, ownership_status) VALUES (?, 's_up', ?, 'Missing Two', 'missing two', '2', 2.0, 'UP2', "
            "'audible', 'missing')", (str(uuid.uuid4()), author_id))
        await conn.execute("UPDATE books SET series_id = 's_up2', sequence = '7', sequence_num = 7.0 "
                           "WHERE title = 'Missing Two'")
        await conn.commit()
    await sync(cfg, fake)
    assert await memberships(cfg, "Missing Two") == [("Omnibus Order", 7.0, 1, "primary"),
                                                     ("Audible Saga", 2.0, 0, "provider")]


# -- 2. corrected author --------------------------------------------------------------------------


async def test_abs_sync_moves_books_and_series_to_a_corrected_author(tmp_path: Path) -> None:
    cfg = abs_settings(tmp_path)
    fake = FakeABS()
    fake.add("li1", "Wandering Inn 1", ("aut_dup", "Pirate Aba"), [("ser_twi", "The Wandering Inn", "1")])
    fake.add("li2", "Other Book", ("aut_real", "pirateaba"), [])
    await sync(cfg, fake)
    async with open_db(cfg.db_path) as conn:
        cur = await conn.execute("SELECT id FROM authors WHERE name = 'Pirate Aba'")
        old_id = (await cur.fetchone())["id"]
        await conn.execute("UPDATE authors SET watch_new_series = 1 WHERE id = ?", (old_id,))
        cur = await conn.execute("SELECT id FROM series WHERE title = 'The Wandering Inn'")
        series_id = (await cur.fetchone())["id"]
        # An upstream (catalog) book in the same series, still missing.
        await conn.execute(
            "INSERT INTO books (id, series_id, author_id, title, normalized_title, sequence, sequence_num, "
            "source_provider, ownership_status) VALUES ('up2', ?, ?, 'Wandering Inn 2', 'wandering inn 2', '2', 2.0, "
            "'audible', 'missing')", (series_id, old_id))
        await conn.commit()

    # The duplicate author is merged in ABS: the book now lists the real author.
    fake.add("li1", "Wandering Inn 1", ("aut_real", "pirateaba"), [("ser_twi", "The Wandering Inn", "1")])
    await sync(cfg, fake)

    authors = await rows(cfg.db_path, "SELECT id, name, watch_new_series FROM authors")
    assert [(a["name"], a["watch_new_series"]) for a in authors] == [("pirateaba", 1)]
    new_id = authors[0]["id"]
    assert {b["title"]: b["author_id"] for b in await rows(cfg.db_path, "SELECT title, author_id FROM books")} == {
        "Wandering Inn 1": new_id, "Wandering Inn 2": new_id, "Other Book": new_id}
    assert (await rows(cfg.db_path, "SELECT author_id FROM series"))[0]["author_id"] == new_id
    search = await rows(cfg.db_path, "SELECT entity_id FROM search_fts WHERE entity_type = 'author'")
    assert [s["entity_id"] for s in search] == [new_id]


async def test_abs_entry_split_in_two_keeps_both_books_apart(tmp_path: Path) -> None:
    """One ABS entry held two books under the wrong title (Runner of Pern / The Skies of Pern)."""
    cfg = abs_settings(tmp_path)
    fake = FakeABS()
    author, old = ("aut_a", "Anne McCaffrey"), ("ser_d", "Dragonriders of Pern Series", "")
    pern = ("ser_p", "Pern Novels", "15")
    fake.add("li0", "The Masterharper of Pern", author, [("ser_p", "Pern Novels", "14")])
    fake.add("li2", "Runner of Pern", author, [old])
    await sync(cfg, fake)
    async with open_db(cfg.db_path) as conn:
        await conn.execute(
            "INSERT INTO books (id, series_id, author_id, title, normalized_title, sequence, sequence_num, asin, "
            "source_provider, ownership_status) SELECT 'up', series_id, author_id, 'The Skies of Pern', "
            "'the skies of pern', '15', 15.0, 'B000000001', 'audible', 'missing' FROM books WHERE abs_item_id = 'li0'")
        await conn.commit()

    # The entry is corrected; the other book gets a new entry, which ABS happens to list first.
    fake.items = []
    fake.add("li1", "Runner of Pern", author, [old])
    fake.add("li2", "The Skies of Pern", author, [pern], asin="B000000002")
    fake.add("li0", "The Masterharper of Pern", author, [("ser_p", "Pern Novels", "14")])
    query = ("SELECT b.title, b.abs_item_id, b.ownership_status, b.sequence, s.title AS series FROM books b "
             "JOIN series s ON s.id = b.series_id WHERE b.abs_item_id IS NOT 'li0'")
    expected = {("The Skies of Pern", "li2", "owned", "15", "Pern Novels"),
                ("Runner of Pern", "li1", "owned", None, "Dragonriders of Pern Series")}
    await sync(cfg, fake)
    assert {tuple(dict(b).values()) for b in await rows(cfg.db_path, query)} == expected
    found = await rows(cfg.db_path, "SELECT book_title FROM search_fts WHERE entity_type = 'book'")
    assert {f["book_title"] for f in found} >= {"The Skies of Pern", "Runner of Pern"}

    # A leftover from before this fix: Runner's row holding the ASIN that belongs to Skies.
    async with open_db(cfg.db_path) as conn:
        await conn.execute("UPDATE books SET asin = 'B000000002' WHERE abs_item_id = 'li1'")
        await conn.commit()
    await sync(cfg, fake)
    assert not [b for b in await rows(cfg.db_path, "SELECT asin FROM books WHERE abs_item_id = 'li1'") if b["asin"]]
    assert {tuple(dict(b).values()) for b in await rows(cfg.db_path, query)} == expected


@pytest.mark.parametrize("status", ["missing", "pending_ingest", "ignored"])
async def test_abs_book_moved_onto_its_missing_copy_joins_it(tmp_path: Path, status: str) -> None:
    """Dragonsblood: no number or ASIN in ABS, then filed as #17 where the missing copy (listed under
    the co-author) already was. Neither the library nor the catalog sync joined the two."""
    cfg = abs_settings(tmp_path)
    fake = FakeABS()
    todd, anne = ("aut_t", "Todd McCaffrey"), ("aut_a", "Anne McCaffrey")
    fake.add("li0", "Dragon Harper", anne, [("ser_p", "Pern Novels", "19")])
    fake.add("li1", "Dragonsblood", todd, [("ser_d", "Dragonriders of Pern Series", "")])
    await sync(cfg, fake)
    async with open_db(cfg.db_path) as conn:
        await conn.execute(
            "INSERT INTO books (id, series_id, author_id, title, normalized_title, sequence, sequence_num, asin, "
            "source_provider, ownership_status) SELECT 'up', series_id, author_id, 'Dragonsblood', 'dragonsblood', "
            "'17', 17.0, 'B002V1LOR4', 'audible', ? FROM books WHERE abs_item_id = 'li0'", (status,))
        # The state the tracker was in: linked to the new series, but without a number there.
        await conn.execute(
            "INSERT INTO book_series (book_id, series_id, sequence, sequence_num, is_primary, source) SELECT b.id, "
            "s.id, NULL, NULL, 0, 'provider' FROM books b, series s WHERE b.abs_item_id = 'li1' AND s.title = 'Pern Novels'")
        await conn.commit()

    fake.add("li1", "Dragonsblood", todd, [("ser_p", "Pern Novels", "17")], asin="B002V1LOR4")
    await sync(cfg, fake)
    books = await rows(cfg.db_path, "SELECT b.asin, b.abs_item_id, b.ownership_status, b.sequence, s.title AS series "
                                    "FROM books b JOIN series s ON s.id = b.series_id WHERE b.title = 'Dragonsblood'")
    assert [tuple(dict(b).values()) for b in books] == [("B002V1LOR4", "li1", "owned", "17", "Pern Novels")]
    assert not await rows(cfg.db_path, "SELECT 1 FROM v_missing_books")


async def test_series_with_several_authors_is_not_moved_back_and_forth(tmp_path: Path) -> None:
    cfg = abs_settings(tmp_path)
    fake = FakeABS()
    fake.add("li1", "Anthology One", ("aut_a", "Ann Author"), [("ser_x", "Shared World", "1")])
    fake.add("li2", "Anthology Two", ("aut_b", "Bob Writer"), [("ser_x", "Shared World", "2")])
    await sync(cfg, fake)
    before = (await rows(cfg.db_path, "SELECT author_id FROM series"))[0]["author_id"]
    fake.items.reverse()  # ABS lists the books in another order
    await sync(cfg, fake)
    assert (await rows(cfg.db_path, "SELECT author_id FROM series"))[0]["author_id"] == before
    assert len(await rows(cfg.db_path, "SELECT id FROM authors")) == 2


async def test_provider_book_keeps_author_when_abs_lists_a_co_author_first(tmp_path: Path) -> None:
    cfg = settings(tmp_path)
    ids = await seed(cfg.db_path, "Brandon Sanderson", "Collab", [{"title": "Joint Book", "sequence": "1"}])
    async with open_db(cfg.db_path) as conn:
        await conn.execute("UPDATE books SET source_provider = 'audible', abs_item_id = 'li1', asin = 'J1' "
                           "WHERE id = ?", (ids["Joint Book"],))
        await conn.execute("INSERT INTO owned_items (abs_item_id, title, author_name) "
                           "VALUES ('li1', 'Joint Book', 'Mary Kowal')")
        await conn.commit()
    fake = FakeABS()
    fake.add("li1", "Joint Book", ("aut_m", "Mary Kowal"), [], asin="J1")
    await sync(cfg.model_copy(update={"ABS_URL": "https://abs.local", "ABS_API_TOKEN": "t", "ABS_LIBRARY_ID": "l"}),
               fake)
    book = (await rows(cfg.db_path, "SELECT author_id FROM books WHERE id = ?", (ids["Joint Book"],)))[0]
    assert book["author_id"] == ids["author"]


# -- 3. ignored main series -----------------------------------------------------------------------


async def _two_series_book(cfg: Settings, main_mode: str, other_mode: str) -> dict[str, str]:
    ids = await seed(cfg.db_path, "Raymond E. Feist", "Riftwar Cycle",
                     [{"title": "Daughter of the Empire", "sequence": "5", "status": "missing"}])
    async with open_db(cfg.db_path) as conn:
        await conn.execute("UPDATE series SET tracking_mode = ? WHERE id = ?", (main_mode, ids["series"]))
        await conn.execute("INSERT INTO series (id, title, normalized_title, author_id, tracking_mode) "
                           "VALUES ('empire', 'The Empire Trilogy', 'the empire trilogy', ?, ?)",
                           (ids["author"], other_mode))
        await conn.execute("INSERT INTO book_series (book_id, series_id, sequence, sequence_num, is_primary, source) "
                           "VALUES (?, 'empire', '1', 1.0, 0, 'abs')", (ids["Daughter of the Empire"],))
        await conn.execute("UPDATE books SET ownership_status = 'missing' WHERE id = ?",
                           (ids["Daughter of the Empire"],))
        await conn.commit()
    return ids


async def test_book_with_ignored_main_series_is_wanted_through_another_series(tmp_path: Path) -> None:
    cfg = settings(tmp_path)
    ids = await _two_series_book(cfg, "ignored", "full_series")
    wanted = await rows(cfg.db_path, "SELECT id, series_id, wanted_series_id, series_title, wanted_sequence, "
                                     "effective_sequence FROM v_missing_books")
    assert wanted == [{"id": ids["Daughter of the Empire"], "series_id": ids["series"], "wanted_series_id": "empire",
                       "series_title": "The Empire Trilogy", "wanted_sequence": "1", "effective_sequence": 1.0}]


async def test_main_series_wins_when_both_are_tracked_and_hidden_when_both_ignored(tmp_path: Path) -> None:
    cfg = settings(tmp_path)
    ids = await _two_series_book(cfg, "full_series", "full_series")
    wanted = await rows(cfg.db_path, "SELECT wanted_series_id, series_title, effective_sequence FROM v_missing_books")
    assert wanted == [{"wanted_series_id": ids["series"], "series_title": "Riftwar Cycle", "effective_sequence": 5.0}]
    async with open_db(cfg.db_path) as conn:
        await conn.execute("UPDATE series SET tracking_mode = 'ignored'")
        await conn.commit()
    assert await rows(cfg.db_path, "SELECT id FROM v_missing_books") == []


async def test_missing_api_lists_the_book_under_the_tracked_series(tmp_path: Path) -> None:
    from backend.main import create_app

    cfg = settings(tmp_path)
    ids = await _two_series_book(cfg, "ignored", "full_series")
    await init_db(cfg.db_path)
    app = create_app(cfg.model_copy(update={"LOGIN_REQUIRED": False}), start_scheduler=False)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://t") as client:
        missing = (await client.get("/api/books/missing")).json()
        assert [(b["series_id"], b["series_title"], b["sequence"]) for b in missing] == [
            ("empire", "The Empire Trilogy", "1")]
        assert len((await client.get("/api/books/missing", params={"series_id": "empire"})).json()) == 1
        assert (await client.get("/api/books/missing", params={"series_id": ids["series"]})).json() == []
        series = {s["id"]: s["missing_count"] for s in (await client.get("/api/series")).json()}
        assert series == {ids["series"]: 0, "empire": 1}


async def test_needs_review_list_shows_the_owned_book_at_the_same_number(tmp_path: Path) -> None:
    from backend.main import create_app

    cfg = settings(tmp_path)
    ids = await seed(cfg.db_path, "Pierce Brown", "Red Rising", [
        {"title": "Light Bringer", "sequence": "6"},
        {"title": "Lightbringer Retitled", "sequence": "6"},
        {"title": "Dark Age", "sequence": "5"},
    ])
    async with open_db(cfg.db_path) as conn:
        await conn.execute("UPDATE books SET ownership_status = 'missing', match_confidence = 'needs_review' "
                           "WHERE id = ?", (ids["Light Bringer"],))
        await conn.commit()
    app = create_app(cfg.model_copy(update={"LOGIN_REQUIRED": False}), start_scheduler=False)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://t") as client:
        [book] = (await client.get("/api/books/needs-review")).json()
    assert {k: book[k] for k in ("id", "title", "sequence", "series_id", "series_title", "author_name")} == {
        "id": ids["Light Bringer"], "title": "Light Bringer", "sequence": "6", "series_id": ids["series"],
        "series_title": "Red Rising", "author_name": "Pierce Brown"}
    assert [o["title"] for o in book["owned_here"]] == ["Lightbringer Retitled"]


async def test_abs_book_keeps_matcher_series_when_abs_has_none_or_another(tmp_path: Path) -> None:
    """Laptop test: "Sabotage" was placed in L.O.R.D.S #4 by the matcher (ABS has no series on it)
    and must not lose it on the next ABS sync. When ABS later gives it another series, the matcher's
    series stays as a provider link."""
    cfg = abs_settings(tmp_path)
    fake = FakeABS()
    fake.add("li1", "Sabotage", ("aut1", "Shantel Tessier"), [])
    await sync(cfg, fake)
    async with open_db(cfg.db_path) as conn:
        cur = await conn.execute("SELECT id FROM authors")
        author_id = (await cur.fetchone())["id"]
        await conn.execute("INSERT INTO series (id, title, normalized_title, author_id) "
                           "VALUES ('lords', 'L.O.R.D.S', 'l o r d s', ?)", (author_id,))
        # What matcher._merge_into does for a series-less ABS row.
        await conn.execute("UPDATE books SET series_id = 'lords', sequence = '4', sequence_num = 4.0 "
                           "WHERE title = 'Sabotage'")
        await conn.commit()
    await sync(cfg, fake)
    assert await memberships(cfg, "Sabotage") == [("L.O.R.D.S", 4.0, 1, "primary")]

    fake.add("li1", "Sabotage", ("aut1", "Shantel Tessier"), [("ser_x", "Lords Reading Order", "9")])
    await sync(cfg, fake)
    assert await memberships(cfg, "Sabotage") == [("Lords Reading Order", 9.0, 1, "primary"),
                                                  ("L.O.R.D.S", 4.0, 0, "provider")]
    await sync(cfg, fake)  # stable on a rerun
    assert await memberships(cfg, "Sabotage") == [("Lords Reading Order", 9.0, 1, "primary"),
                                                  ("L.O.R.D.S", 4.0, 0, "provider")]


async def test_a_range_set_in_abs_wins_over_the_box_set_title(tmp_path: Path) -> None:
    """ "Complete Series" at #1 only counts for book 1 until ABS numbers it 1-3."""
    from backend.matcher import apply_omnibus_ownership, mark_title_box_sets

    cfg = abs_settings(tmp_path)
    fake = FakeABS()
    fake.add("li1", "Savages: Complete Series", ("aut1", "Ann Author"), [("ser1", "Savages", "1")])
    await sync(cfg, fake)

    async def catalog() -> dict[str, str]:
        async with open_db(cfg.db_path) as conn:
            cur = await conn.execute("SELECT id, author_id FROM series")
            series = await cur.fetchone()
            for n in (1, 2, 3):
                await conn.execute(
                    "INSERT OR IGNORE INTO books (id, series_id, author_id, title, normalized_title, sequence, sequence_num, "
                    "source_provider, ownership_status) VALUES (?, ?, ?, ?, ?, ?, ?, 'audible', 'missing')",
                    (f"v{n}", series["id"], series["author_id"], f"Volume {n}", f"volume {n}", str(n), n))
            await mark_title_box_sets(conn, series["id"])
            await apply_omnibus_ownership(conn, series["id"])
            await conn.commit()
        return {r["id"]: r["ownership_status"] for r in await rows(cfg.db_path, "SELECT * FROM books WHERE id LIKE 'v_'")}

    assert await catalog() == {"v1": "owned_via_omnibus", "v2": "missing", "v3": "missing"}
    fake.add("li1", "Savages: Complete Series", ("aut1", "Ann Author"), [("ser1", "Savages", "1-3")])
    await sync(cfg, fake)
    assert set((await catalog()).values()) == {"owned_via_omnibus"}
