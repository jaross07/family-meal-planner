"""Eight tracker fixes Justin asked for on December 27, 2026."""

from __future__ import annotations

import asyncio
from pathlib import Path
from typing import Any

from backend.catalog_sync import sync_catalog
from backend.db import open_db
from backend.discovery import add_watch_author, discover_new_series, find_series
from backend.watch_link import refresh_standalones
from tests.test_phase1_5 import FakeABS, abs_settings, sync
from tests.test_removals import library
from tests.test_session3 import NO_LIMIT, TODAY, FakeAudible, product, router, rows, seed, settings
from tests.test_session4 import make_settings
from tests.test_watch_link import WRITE, _client

PLACEHOLDER = "ZZZ - Series Advisor Placeholder"


async def catalog(cfg: Any, fake: FakeAudible) -> None:
    async with open_db(cfg.db_path) as conn:
        await conn.execute("UPDATE series SET next_sync_after = NULL")
        await conn.commit()
    result = await sync_catalog(settings=cfg, transport=router(fake), provider_kwargs=NO_LIMIT, today=TODAY,
                                fetch_covers=False)
    assert not result.errors


async def states(cfg: Any) -> dict[str, str]:
    return {r["title"]: r["ownership_status"] for r in await rows(cfg.db_path, "SELECT * FROM books")}


async def add_book(cfg: Any, book_id: str, title: str, seq: str, series: str, **cols: Any) -> None:
    """An upstream (not library) book in the given series."""
    async with open_db(cfg.db_path) as conn:
        cursor = await conn.execute("SELECT author_id FROM series WHERE id = ?", (series,))
        author = (await cursor.fetchone())["author_id"]
        values = {"id": book_id, "series_id": series, "author_id": author, "title": title,
                  "normalized_title": title.lower(), "sequence": seq, "sequence_num": float(seq),
                  "source_provider": "audible", **cols}
        await conn.execute(f"INSERT INTO books ({', '.join(values)}) VALUES ({', '.join('?' for _ in values)})",
                           tuple(values.values()))
        await conn.commit()


async def series_id(cfg: Any) -> str:
    return (await rows(cfg.db_path, "SELECT id FROM series"))[0]["id"]


async def execute(cfg: Any, sql: str, params: tuple[Any, ...] = ()) -> None:
    async with open_db(cfg.db_path) as conn:
        await conn.execute(sql, params)
        await conn.commit()


# -- 1. placeholders --------------------------------------------------------------------------------


def pern() -> FakeAudible:
    fake = FakeAudible()
    kw: dict[str, Any] = dict(series_asin="PERN", series_title="Pern", author="Anne McCaffrey")
    fake.add(product("P1", "Dragonflight", "1", publisher="Brilliance", **kw))
    fake.add(product("P2", "Dragonquest", "2", publisher="Brilliance", **kw))
    fake.add(product("X2", "Dragonquest", "2", publisher=PLACEHOLDER, release="2200-01-01", **kw))
    fake.add(product("X3", "Never Recorded", "3", publisher=PLACEHOLDER, release="2200-01-01", **kw))
    fake.series["PERN"] = ("Pern", ["P1", "P2", "X2", "X3"])
    return fake


async def test_placeholder_listings_are_skipped_and_old_ones_cleared(tmp_path: Path) -> None:
    for stored_before in (False, True):
        cfg = settings(tmp_path / str(stored_before))
        ids = await seed(cfg.db_path, "Anne McCaffrey", "Pern",
                         [{"title": "Dragonflight", "sequence": "1", "asin": "P1"}], audible_series_asin="PERN")
        if stored_before:
            # Seen first as a placeholder, with the real listing joined to it: the real one stays.
            # An old working title goes.
            await add_book(cfg, "two", "Working Title", "2", ids["series"], asin="X2", alt_asins_json='["P2"]',
                           publisher=PLACEHOLDER, release_date="2200-01-01")
            await add_book(cfg, "three", "Never Recorded", "3", ids["series"], asin="X3", publisher=PLACEHOLDER)
        await catalog(cfg, pern())
        assert await states(cfg) == {"Dragonflight": "owned", "Dragonquest": "missing"}
        kept = (await rows(cfg.db_path, "SELECT * FROM books WHERE title = 'Dragonquest'"))[0]
        assert (kept["asin"], kept["alt_asins_json"], kept["publisher"]) == ("P2", None, "Brilliance")
        assert not stored_before or kept["id"] == "two"
        if stored_before:
            assert kept["release_date"] == "2020-01-01" and kept["release_status"] == "released"
            assert await rows(cfg.db_path, "SELECT 1 FROM notifications_log WHERE book_id = 'two'") == []


async def test_a_link_to_a_placeholder_is_refused(tmp_path: Path) -> None:
    cfg = make_settings(tmp_path)
    fake = FakeAudible()
    fake.add(product("B0PLACE001", "Never Recorded", None, publisher=PLACEHOLDER))
    _, client = await _client(cfg, fake)
    async with client:
        resp = await client.post("/api/watchlist/link", json={"link": "B0PLACE001"}, headers=WRITE)
    assert resp.status_code == 404 and "placeholder" in resp.json()["detail"]
    assert await states(cfg) == {}


# -- 2. foreign editions ----------------------------------------------------------------------------

BLOOD, LEAF = "Written in My Own Heart's Blood", "A Leaf on the Wind of All Hallows"


def outlander() -> FakeAudible:
    fake = FakeAudible()
    kw: dict[str, Any] = dict(series_asin="OUT", series_title="Outlander", author="Diana Gabaldon", publisher="RB")
    us, intl = ["US", "CA"], ["GB", "AU"]
    fake.add(product("US8", BLOOD, "8", distribution_rights_region=us, **kw))
    fake.add(product("US85", LEAF, "8.5", distribution_rights_region=us, **kw))
    fake.add(product("INTL", f"{BLOOD} (International Edition)", "8.5", distribution_rights_region=intl, **kw))
    fake.series["OUT"] = ("Outlander", ["US8", "US85", "INTL"])
    return fake


async def test_misnumbered_foreign_edition_goes_with_its_title(tmp_path: Path) -> None:
    for asin in ("US8", "INTL"):
        cfg = settings(tmp_path / asin, AUDIBLE_REGIONS="us,uk")
        await seed(cfg.db_path, "Diana Gabaldon", "Outlander", [{"title": BLOOD, "sequence": "8", "asin": asin}],
                   audible_series_asin="OUT")
        await catalog(cfg, outlander())
        assert await states(cfg) == {BLOOD: "owned", LEAF: "missing"}


async def test_foreign_edition_joined_to_the_wrong_book_before_is_moved(tmp_path: Path) -> None:
    cfg = settings(tmp_path, AUDIBLE_REGIONS="us,uk")
    ids = await seed(cfg.db_path, "Diana Gabaldon", "Outlander", [{"title": BLOOD, "sequence": "8", "asin": "US8"}],
                     audible_series_asin="OUT")
    await add_book(cfg, "leaf", LEAF, "8.5", ids["series"], asin="US85", alt_asins_json='["INTL"]')
    for _ in range(2):
        await catalog(cfg, outlander())
        # The novella keeps its own row: it must not be folded into book 8.
        assert await states(cfg) == {BLOOD: "owned", LEAF: "missing"}
    alts = {r["asin"]: r["alt_asins_json"] for r in await rows(cfg.db_path, "SELECT * FROM books")}
    assert alts == {"US8": '["INTL"]', "US85": None}


async def test_owned_foreign_edition_gives_the_wrong_book_back(tmp_path: Path) -> None:
    """The international edition is the owned copy, and the novella was folded into it before."""
    cfg = settings(tmp_path, AUDIBLE_REGIONS="us,uk")
    await seed(cfg.db_path, "Diana Gabaldon", "Outlander", [{"title": BLOOD, "sequence": "8", "asin": "INTL"}],
               audible_series_asin="OUT")
    await execute(cfg, """UPDATE books SET alt_asins_json = '["US85"]' WHERE asin = 'INTL'""")
    for _ in range(2):
        await catalog(cfg, outlander())
        assert await states(cfg) == {BLOOD: "owned", LEAF: "missing"}


# -- 3. box sets ------------------------------------------------------------------------------------


def savages(set_title: str, set_number: str) -> FakeAudible:
    fake = FakeAudible()
    kw: dict[str, Any] = dict(series_asin="DBS", series_title="Dirty Broken Savages", author="Eva Ashwood", publisher="E")
    for i, name in enumerate(["Kings of Chaos", "Queen of Anarchy", "Reign of Wrath", "Empire of Ruin", "Fifth"], 1):
        fake.add(product(f"D{i}", name, str(i), **kw))
    fake.add(product("DBOX", set_title, set_number, **kw))
    fake.series["DBS"] = ("Dirty Broken Savages", ["DBOX", "D1", "D2", "D3", "D4", "D5"])
    return fake


async def test_box_set_takes_the_range_audible_lists(tmp_path: Path) -> None:
    title = "Dirty Broken Savages: Complete Series"
    for asin in (None, "DBOX"):
        cfg = settings(tmp_path / str(asin))
        await seed(cfg.db_path, "Eva Ashwood", "Dirty Broken Savages", [{"title": title, "sequence": "1", "asin": asin}],
                   audible_series_asin="DBS")
        for _ in range(2):
            await catalog(cfg, savages(title, "1-4"))
            got = await states(cfg)
            assert (got.pop(title), got.pop("Fifth")) == ("owned", "missing")
            assert list(got.values()) == ["owned_via_omnibus"] * 4


async def test_box_range_does_not_leak_into_another_series(tmp_path: Path) -> None:
    """"Mage Errant: Publisher's Pack" is 1-2 in Mage Errant and #1 in The Aetheriad."""
    def book(asin: str, title: str, errant: str, aetheriad: str) -> dict[str, Any]:
        p = product(asin, title, errant, series_asin="ME", series_title="Mage Errant", author="John Bierce", publisher="P")
        p["relationships"].append({"asin": "AE", "relationship_to_product": "parent", "relationship_type": "series",
                                   "sequence": aetheriad, "title": "The Aetheriad"})
        return p

    cfg = settings(tmp_path)
    fake = FakeAudible()
    fake.add(book("PACK", "Mage Errant: Publisher's Pack", "1-2", "1"))
    fake.add(book("M3", "A Traitor in Skyhold", "3", "2"))
    fake.series.update(ME=("Mage Errant", ["PACK", "M3"]), AE=("The Aetheriad", ["PACK", "M3"]))
    ids = await seed(cfg.db_path, "John Bierce", "Mage Errant",
                     [{"title": "Mage Errant: Publisher's Pack", "sequence": "1", "asin": "PACK"}],
                     audible_series_asin="ME")
    await execute(cfg, "INSERT INTO series (id, title, normalized_title, author_id, audible_series_asin) "
                       "VALUES ('ae', 'The Aetheriad', 'the aetheriad', ?, 'AE')", (ids["author"],))
    for _ in range(2):
        await catalog(cfg, fake)
        assert (await states(cfg))["A Traitor in Skyhold"] == "missing"


async def test_box_range_set_by_hand(tmp_path: Path) -> None:
    cfg = make_settings(tmp_path)
    title = "The Savages Collection"
    ids = await seed(cfg.db_path, "Eva Ashwood", "Dirty Broken Savages",
                     [{"title": title, "sequence": "1", "asin": "DBOX"}], audible_series_asin="DBS")
    fake = savages(title, "1")
    await catalog(cfg, fake)
    _, client = await _client(cfg, fake)

    async def put(start: int | None, end: int | None) -> int:
        body = {"start": start, "end": end}
        return (await client.put(f"/api/books/{ids[title]}/box-range", json=body, headers=WRITE)).status_code

    async def in_set() -> set[str]:
        return {t for t, s in (await states(cfg)).items() if s == "owned_via_omnibus"}

    middle = {"Queen of Anarchy", "Reign of Wrath", "Empire of Ruin"}
    async with client:
        assert [await put(3, 1), await put(1, None)] == [422, 422]
        assert await put(1, 4) == 200
        assert await in_set() >= middle and "Fifth" not in await in_set()
        await catalog(cfg, fake)  # a sync leaves it alone
        assert await in_set() >= middle
        assert await put(1, 2) == 200
        assert await in_set() & middle == {"Queen of Anarchy"}
        assert await put(None, None) == 200
        assert await in_set() == set()


async def box_library(cfg: Any) -> FakeABS:
    """A box set of books 1-2 (book 2 counted through it) and book 9 in the library."""
    lib = FakeABS()
    author = ("aut1", "Eva Ashwood")
    lib.add("box", "Savages Books 1-2", author, [("ser", "Savages", "1-2")], asin="BX")
    lib.add("nine", "Nine", author, [("ser", "Savages", "9")])
    await sync(cfg, lib)
    await add_book(cfg, "two", "Queen", "2", await series_id(cfg), ownership_status="owned_via_omnibus")
    return lib


async def test_books_in_a_box_set_go_back_to_missing_when_it_leaves(tmp_path: Path) -> None:
    cfg = abs_settings(tmp_path)
    lib = await box_library(cfg)
    await sync(cfg, lib)
    assert (await states(cfg))["Queen"] == "owned_via_omnibus"
    lib.items = [i for i in lib.items if i["id"] != "box"]
    await sync(cfg, lib)
    assert await states(cfg) == {"Savages Books 1-2": "missing", "Nine": "owned", "Queen": "missing"}


# -- 4. "No longer wanted" elsewhere -----------------------------------------------------------------


async def test_author_page_and_up_next_say_what_is_on_the_server(tmp_path: Path) -> None:
    cfg = make_settings(tmp_path)
    ids = await library(cfg)
    await execute(cfg, "INSERT INTO abs_profiles (id, display_name, token_setting_key, is_default) "
                       "VALUES ('me', 'Me', 'ABS_API_TOKEN', 1)")
    await execute(cfg, "INSERT INTO profile_progress (profile_id, abs_item_id, progress, last_listened_at) "
                       "VALUES ('me', ?, 0.5, CAST(strftime('%s','now') AS INTEGER) * 1000)", (ids["item:Book One"],))
    _, client = await _client(cfg, FakeAudible())
    async with client:
        card = (await client.get("/api/up-next")).json()["series"][0]
        author = (await client.get(f"/api/authors/{ids['author']}")).json()
    assert (card["listening"]["title"], card["listening"]["on_server"]) == ("Book One", 1)
    assert (card["next"]["title"], card["next"]["on_server"]) == ("Book Two", 1)
    assert [b["on_server"] for b in author["books"]] == [1, 1, 1]


# -- 5. removed, then added again ---------------------------------------------------------------------

MARK = "INSERT INTO removal_requests (id, kind, book_id, requested_by) SELECT 'req', 'book', id, 'Kid' FROM books WHERE asin = ?"


async def test_a_removed_book_added_again_is_owned(tmp_path: Path) -> None:
    cfg = abs_settings(tmp_path)
    lib = FakeABS()
    author = ("aut1", "Ann Author")
    lib.add("a1", "Book One", author, [("ser", "Saga", "1")], asin="B1")
    lib.add("a2", "Book Two", author, [("ser", "Saga", "2")], asin="B2")
    await sync(cfg, lib)
    await execute(cfg, MARK, ("B1",))
    without = [i for i in lib.items if i["id"] == "a2"]
    lib.items = without
    await sync(cfg, lib)
    assert (await states(cfg))["Book One"] == "ignored"

    lib.add("a9", "Book One", author, [("ser", "Saga", "1")], asin="B1")
    await sync(cfg, lib)
    assert await states(cfg) == {"Book One": "owned", "Book Two": "owned"}

    # The old decision was about the old copy: if this one goes, the book is missing again.
    lib.items = without
    await sync(cfg, lib)
    assert (await states(cfg))["Book One"] == "missing"


async def test_a_removed_box_set_added_again_brings_its_books(tmp_path: Path) -> None:
    cfg = abs_settings(tmp_path)
    lib = await box_library(cfg)
    await execute(cfg, MARK, ("BX",))
    lib.items = [i for i in lib.items if i["id"] != "box"]
    await sync(cfg, lib)
    assert await states(cfg) == {"Savages Books 1-2": "ignored", "Queen": "ignored", "Nine": "owned"}
    lib.add("box2", "Savages Books 1-2", ("aut1", "Eva Ashwood"), [("ser", "Savages", "1-2")], asin="BX")
    await sync(cfg, lib)
    assert await states(cfg) == {"Savages Books 1-2": "owned", "Queen": "owned_via_omnibus", "Nine": "owned"}


# -- 6. misspelled authors ----------------------------------------------------------------------------


def wight() -> FakeAudible:
    fake = FakeAudible()
    hits = [product("W1", "Unsouled", None, author="Will Wight"), product("W2", "Other", None, author="Dakota Krout"),
            product("T1", "The Hobbit", None, author="J. R. R. Tolkien")]

    def search(params: dict[str, str]) -> list[dict[str, Any]]:
        # As Audible answers: nothing for a misspelled author, the right books for the same keywords.
        def key(name: str) -> str:
            return name.replace(" ", "").replace(".", "").lower()
        if "author" in params:
            return [h for h in hits if key(h["authors"][0]["name"]) == key(params["author"])]
        return hits
    fake.search_results = search
    return fake


async def test_following_a_misspelled_author_asks_first(tmp_path: Path) -> None:
    cfg = make_settings(tmp_path)
    fake = wight()
    _, client = await _client(cfg, fake)

    async def follow(name: str, **extra: Any) -> dict[str, Any]:
        resp = await client.post("/api/watchlist/author", json={"name": name, **extra}, headers=WRITE)
        assert resp.is_success, resp.text
        return resp.json()

    async def names() -> list[str]:
        return sorted(r["name"] for r in await rows(cfg.db_path, "SELECT name FROM authors"))

    async with client:
        assert await follow("Wil Wight") == {"kind": "confirm", "name": "Wil Wight", "suggestions": ["Will Wight"],
                                             "checked": True}
        assert (await follow("Zzxq Nobody"))["suggestions"] == []
        assert await names() == []
        # The right name, or only punctuated differently: followed under Audible's spelling.
        assert (await follow("will wight"))["name"] == "Will Wight"
        assert (await follow("JRR Tolkien"))["name"] == "J. R. R. Tolkien"
        assert (await follow("New Author", as_typed=True))["kind"] == "author"
        fake.fail = True
        assert (await follow("Someone Else"))["checked"] is False
        assert await names() == ["J. R. R. Tolkien", "New Author", "Will Wight"]
        listed = (await client.get("/api/authors/followed")).json()
    assert [a["empty"] for a in listed] == [1, 1, 1]


async def test_following_an_author_with_books_needs_no_lookup(tmp_path: Path) -> None:
    cfg = make_settings(tmp_path)
    await seed(cfg.db_path, "Ann Author", "Saga", [{"title": "Book One", "sequence": "1"}])
    fake = wight()
    _, client = await _client(cfg, fake)
    async with client:
        resp = await client.post("/api/watchlist/author", json={"name": "ann author"}, headers=WRITE)
    assert resp.json()["kind"] == "author" and fake.searches == []


# -- 7. pasted links ----------------------------------------------------------------------------------


def renamed() -> FakeAudible:
    fake = FakeAudible()
    kw: dict[str, Any] = dict(series_asin="B0SERIES01", series_title="Audible's Name", author="Ann Author", publisher="P")
    for i, title in enumerate(["First", "Second", "Third"], 1):
        fake.add(product(f"B0BOOK000{i}", title, str(i), **kw))
    fake.series["B0SERIES01"] = ("Audible's Name", ["B0BOOK0001", "B0BOOK0002", "B0BOOK0003"])
    return fake


async def paste(cfg: Any, link: str) -> dict[str, Any]:
    app, client = await _client(cfg, renamed())
    async with client:
        resp = await client.post("/api/watchlist/link", json={"link": link}, headers=WRITE)
        assert resp.status_code == 201, resp.text
        await asyncio.gather(*app.state.background)
    return resp.json()


async def linked(cfg: Any) -> list[tuple[str, str | None]]:
    return [(s["title"], s["audible_series_asin"]) for s in await rows(cfg.db_path, "SELECT * FROM series")]


async def test_link_to_an_owned_book_uses_the_series_it_is_in(tmp_path: Path) -> None:
    for asin in ("B0BOOK0001", None):  # library books often have no ASIN
        cfg = make_settings(tmp_path / str(asin))
        await seed(cfg.db_path, "Ann Author", "Shelf Name", [{"title": "First", "sequence": "1", "asin": asin}])
        body = await paste(cfg, "B0BOOK0001")
        assert (body["series_title"], body["audible_series"], body["owned"]) == ("Shelf Name", "Audible's Name", True)
        assert await linked(cfg) == [("Shelf Name", "B0SERIES01")]
        # Linked, so the rest of the series was filled in under the library's name for it.
        assert await states(cfg) == {"First": "owned", "Second": "missing", "Third": "missing"}


async def test_link_at_another_number_does_not_link_the_series(tmp_path: Path) -> None:
    """#7 here and #1 at Audible: the same book, but not the same series."""
    cfg = make_settings(tmp_path)
    await seed(cfg.db_path, "Ann Author", "Umbrella", [{"title": "First", "sequence": "7", "asin": "B0BOOK0001"}])
    await paste(cfg, "B0BOOK0001")
    assert await linked(cfg) == [("Umbrella", None)]


async def test_link_finds_the_series_under_a_longer_name(tmp_path: Path) -> None:
    cfg = make_settings(tmp_path)
    await seed(cfg.db_path, "Ann Author", "The Audible's Name Series", [{"title": "First", "sequence": "1"}])
    await paste(cfg, "B0BOOK0003")
    assert await linked(cfg) == [("The Audible's Name Series", "B0SERIES01")]


# -- 8. matcher leftovers -----------------------------------------------------------------------------


async def test_followed_author_release_shows_under_its_tracked_series(tmp_path: Path) -> None:
    """A new book whose main series is ignored but that is also in a tracked one."""
    cfg = make_settings(tmp_path)
    ids = await seed(cfg.db_path, "Ann Author", "Ignored Series", [], tracking_mode="ignored")
    await execute(cfg, "UPDATE authors SET watch_new_series = 1")
    await execute(cfg, "INSERT INTO series (id, title, normalized_title, author_id) "
                       "VALUES ('kept', 'Kept Series', 'kept series', ?)", (ids["author"],))
    await add_book(cfg, "b", "New One", "9", ids["series"], release_date="2099-01-01", release_status="upcoming")
    _, client = await _client(cfg, FakeAudible())
    async with client:
        assert (await client.get("/api/authors/releases")).json() == []
        await execute(cfg, "INSERT INTO book_series (book_id, series_id, sequence, sequence_num) VALUES ('b', 'kept', '2', 2)")
        got = (await client.get("/api/authors/releases")).json()
    assert [(b["title"], b["series_id"], b["series_title"], b["sequence"]) for b in got] \
        == [("New One", "kept", "Kept Series", "2")]


# -- found in review ----------------------------------------------------------------------------------


async def test_a_bigger_box_set_does_not_change_the_owned_one(tmp_path: Path) -> None:
    for asin in ("B12", None):
        cfg = settings(tmp_path / str(asin))
        fake = savages("Savages Box Set: Books 1-2", "1-2")
        fake.products["B12"] = {**fake.products.pop("DBOX"), "asin": "B12"}
        fake.add(product("B14", "Savages Box Set: Books 1-4", "1-4", series_asin="DBS",
                         series_title="Dirty Broken Savages", author="Eva Ashwood", publisher="E"))
        fake.series["DBS"] = ("Dirty Broken Savages", ["B14", "B12", "D1", "D2", "D3", "D4", "D5"])
        await seed(cfg.db_path, "Eva Ashwood", "Dirty Broken Savages",
                   [{"title": "Savages Box Set: Books 1-2", "sequence": "1", "asin": asin}], audible_series_asin="DBS")
        for _ in range(2):
            await catalog(cfg, fake)
            got = await states(cfg)
            assert (got["Queen of Anarchy"], got["Reign of Wrath"], got["Empire of Ruin"]) \
                == ("owned_via_omnibus", "missing", "missing")


async def test_a_range_typed_in_audiobookshelf_wins_over_audible(tmp_path: Path) -> None:
    cfg = abs_settings(tmp_path)
    title = "Dirty Broken Savages: Complete Series"
    lib = FakeABS()
    for number in ("1", "1-3"):  # renumbered after the first sync
        lib.items = []
        lib.add("box", title, ("aut1", "Eva Ashwood"), [("ser", "Dirty Broken Savages", number)], asin="DBOX")
        await sync(cfg, lib)
    await execute(cfg, "UPDATE series SET audible_series_asin = 'DBS'")
    for _ in range(2):
        await catalog(cfg, savages(title, "1-4"))
        got = await states(cfg)
        assert (got["Reign of Wrath"], got["Empire of Ruin"]) == ("owned_via_omnibus", "missing")


async def test_an_ignored_placeholder_stays_ignored(tmp_path: Path) -> None:
    cfg = settings(tmp_path)
    ids = await seed(cfg.db_path, "Anne McCaffrey", "Pern", [{"title": "Dragonflight", "sequence": "1", "asin": "P1"}],
                     audible_series_asin="PERN")
    for book_id, title, seq, asin in (("two", "Dragonquest", "2", "X2"), ("three", "Never Recorded", "3", "X3")):
        await add_book(cfg, book_id, title, seq, ids["series"], asin=asin, ownership_status="ignored",
                       release_date="2200-01-01")
    for _ in range(2):
        await catalog(cfg, pern())
        assert await states(cfg) == {"Dragonflight": "owned", "Dragonquest": "ignored", "Never Recorded": "ignored"}
    assert (await rows(cfg.db_path, "SELECT asin FROM books WHERE id = 'two'"))[0]["asin"] == "P2"
    assert await rows(cfg.db_path, "SELECT event_type FROM notifications_log WHERE book_id = 'two'") == []


async def test_up_next_counts_a_box_set_in_each_series_own_numbers(tmp_path: Path) -> None:
    cfg = make_settings(tmp_path)
    ids = await seed(cfg.db_path, "Eva Ashwood", "Main", [{"title": "The Set", "sequence": "1"}])
    box = ids["The Set"]
    await execute(cfg, "UPDATE books SET is_omnibus = 1, omnibus_start = 1, omnibus_end = 4 WHERE id = ?", (box,))
    await execute(cfg, "INSERT INTO series (id, title, normalized_title, author_id) VALUES ('o', 'Other', 'other', ?)",
                  (ids["author"],))
    await execute(cfg, "INSERT INTO book_series (book_id, series_id, sequence, sequence_num) VALUES (?, 'o', '1', 1)", (box,))
    for n in (2, 5):
        await add_book(cfg, f"m{n}", f"Main {n}", str(n), ids["series"])
        await add_book(cfg, f"o{n}", f"Other {n}", str(n), "o")
    await execute(cfg, "INSERT INTO abs_profiles (id, display_name, token_setting_key, is_default) "
                       "VALUES ('me', 'Me', 'ABS_API_TOKEN', 1)")
    await execute(cfg, "INSERT INTO owned_items (abs_item_id, title, author_name) "
                       "SELECT abs_item_id, title, 'x' FROM books WHERE id = ? "
                       "AND abs_item_id NOT IN (SELECT abs_item_id FROM owned_items)", (box,))
    await execute(cfg, "INSERT INTO profile_progress (profile_id, abs_item_id, progress, last_listened_at) "
                       "SELECT 'me', abs_item_id, 0.5, CAST(strftime('%s','now') AS INTEGER) * 1000 FROM books "
                       "WHERE id = ?", (box,))
    _, client = await _client(cfg, FakeAudible())
    async with client:
        cards = (await client.get("/api/up-next")).json()["series"]
    assert {c["series_title"]: c["next"]["title"] for c in cards} == {"Main": "Main 5", "Other": "Other 2"}


async def test_a_book_in_two_audible_series_links_the_one_with_the_same_name(tmp_path: Path) -> None:
    for shelf, expected in (("The Riftwar Saga", "SAGA"), ("Midkemia", None)):
        cfg = make_settings(tmp_path / shelf)
        fake = FakeAudible()
        p = product("B0MAGICIAN", "Magician", "1", series_asin="CYCLE", series_title="Riftwar Cycle", author="Ray Feist")
        p["relationships"].append({"asin": "SAGA", "relationship_to_product": "parent", "relationship_type": "series",
                                   "sequence": "1", "title": "Riftwar Saga"})
        fake.add(p)
        fake.series.update(CYCLE=("Riftwar Cycle", ["B0MAGICIAN"]), SAGA=("Riftwar Saga", ["B0MAGICIAN"]))
        await seed(cfg.db_path, "Ray Feist", shelf, [{"title": "Magician", "sequence": "1", "asin": "B0MAGICIAN"}])
        app, client = await _client(cfg, fake)
        async with client:
            body = (await client.post("/api/watchlist/link", json={"link": "B0MAGICIAN"}, headers=WRITE)).json()
            linked_to = await linked(cfg)
            await asyncio.gather(*app.state.background)
        assert linked_to == [(shelf, expected)]
        assert body["audible_series"] == (None if expected else "Riftwar Cycle")


async def test_an_ignored_series_is_not_turned_on_by_the_nightly_refresh(tmp_path: Path) -> None:
    cfg = make_settings(tmp_path)
    ids = await seed(cfg.db_path, "Will Wight", "The Foo Series", [], tracking_mode="ignored")
    await execute(cfg, "INSERT INTO books (id, author_id, title, normalized_title, asin, source_provider, watched) "
                       "VALUES ('w', ?, 'New One', 'new one', 'B0NEWONE01', 'audible', 1)", (ids["author"],))
    fake = FakeAudible()
    fake.add(product("B0NEWONE01", "New One", "1", author="Will Wight", series_asin="FOO", series_title="Foo"))
    result = await refresh_standalones(settings=cfg, transport=router(fake, covers=False), provider_kwargs=NO_LIMIT,
                                       today=TODAY)
    assert (result.checked, result.moved_to_series) == (1, 0)
    assert [s["tracking_mode"] for s in await rows(cfg.db_path, "SELECT * FROM series")] == ["ignored"]


async def test_a_trilogy_is_not_the_saga_of_the_same_name(tmp_path: Path) -> None:
    cfg = make_settings(tmp_path)
    ids = await seed(cfg.db_path, "Ann Author", "Foo Saga", [{"title": "Old", "sequence": "1"}])
    async with open_db(cfg.db_path) as conn:
        for name, found in (("Foo Trilogy", False), ("Foo (Chronological)", False), ("The Foo Saga Series", True)):
            assert (await find_series(conn, name, ids["author"]) is not None) == found, name


async def test_following_an_author_spelled_differently_uses_the_one_in_the_library(tmp_path: Path) -> None:
    cfg = make_settings(tmp_path)
    await seed(cfg.db_path, "JRR Tolkien", "Middle-earth", [{"title": "The Hobbit", "sequence": "1"}])
    recent = product("B0HOBBIT01", "The Hobbit", None, author="J. R. R. Tolkien", release=TODAY.isoformat())
    fresh = product("B0NEWTOLK1", "Lost Letters", None, author="J. R. R. Tolkien", release=TODAY.isoformat())
    fake = FakeAudible()
    fake.search_results = lambda params: [recent, fresh]
    _, client = await _client(cfg, fake)
    async with client:
        for extra in ({}, {"as_typed": True}):
            body = (await client.post("/api/watchlist/author", json={"name": "J. R. R. Tolkien", **extra},
                                      headers=WRITE)).json()
            assert (body["kind"], body["name"]) == ("author", "JRR Tolkien")
    await discover_new_series(settings=cfg, transport=router(fake, covers=False), provider_kwargs=NO_LIMIT, today=TODAY)
    assert [a["name"] for a in await rows(cfg.db_path, "SELECT name FROM authors")] == ["JRR Tolkien"]
    assert await states(cfg) == {"The Hobbit": "owned", "Lost Letters": "missing"}


async def test_removing_one_box_set_leaves_the_others_books_alone(tmp_path: Path) -> None:
    """Book 2 stopped being in the first set (renumbered) before the second one was removed."""
    cfg = abs_settings(tmp_path)
    lib = await box_library(cfg)
    lib.add("late", "Savages Books 5-6", ("aut1", "Eva Ashwood"), [("ser", "Savages", "5-6")], asin="BY")
    await sync(cfg, lib)
    await add_book(cfg, "six", "Six", "6", await series_id(cfg), ownership_status="owned_via_omnibus")
    await execute(cfg, "UPDATE books SET omnibus_end = 1, sequence = '1', omnibus_locked = 1 WHERE asin = 'BX'")
    await execute(cfg, MARK, ("BY",))
    lib.items = [i for i in lib.items if i["id"] != "late"]
    await sync(cfg, lib)
    got = await states(cfg)
    assert (got["Queen"], got["Six"], got["Savages Books 5-6"]) == ("missing", "ignored", "ignored")


async def test_a_released_volume_goes_by_its_own_date(tmp_path: Path) -> None:
    cfg = make_settings(tmp_path)
    ids = await seed(cfg.db_path, "Eva Ashwood", "Savages", [{"title": "The Set", "sequence": "1"}])
    await add_book(cfg, "ten", "Ten", "10", ids["series"], ownership_status="owned_via_omnibus",
                   release_date="2099-01-01", release_status="released")
    _, client = await _client(cfg, FakeAudible())
    async with client:
        await client.put(f"/api/books/{ids['The Set']}/box-range", json={"start": 1, "end": 8}, headers=WRITE)
    ten = (await rows(cfg.db_path, "SELECT * FROM books WHERE id = 'ten'"))[0]
    assert (ten["ownership_status"], ten["release_status"]) == ("missing", "upcoming")


async def test_clearing_a_typed_range_goes_back_to_the_one_audible_lists(tmp_path: Path) -> None:
    cfg = make_settings(tmp_path)
    title = "Dirty Broken Savages: Complete Series"
    ids = await seed(cfg.db_path, "Eva Ashwood", "Dirty Broken Savages",
                     [{"title": title, "sequence": "1", "asin": "DBOX"}], audible_series_asin="DBS")
    fake = savages(title, "1-4")
    await catalog(cfg, fake)
    app, client = await _client(cfg, fake)
    async with client:
        for body in ({"start": 1, "end": 2}, {"start": None, "end": None}):
            assert (await client.put(f"/api/books/{ids[title]}/box-range", json=body, headers=WRITE)).is_success
        await asyncio.gather(*app.state.background)
    got = await states(cfg)
    assert (got["Empire of Ruin"], got["Fifth"]) == ("owned_via_omnibus", "missing")


async def test_a_typed_range_survives_the_set_being_bought(tmp_path: Path) -> None:
    cfg = settings(tmp_path)
    ids = await seed(cfg.db_path, "Eva Ashwood", "Dirty Broken Savages",
                     [{"title": "Savages: The Complete Series", "sequence": "1"}], audible_series_asin="DBS")
    await add_book(cfg, "set", "Savages: Complete Series", "1", ids["series"], asin="DBOX", is_omnibus=1,
                   omnibus_start=1, omnibus_end=4, omnibus_locked=1)
    await catalog(cfg, savages("Savages: Complete Series", "1"))
    got = await states(cfg)
    assert "Savages: Complete Series" not in got
    assert (got["Empire of Ruin"], got["Fifth"]) == ("owned_via_omnibus", "missing")


async def test_a_library_book_joins_the_author_followed_under_another_spelling(tmp_path: Path) -> None:
    cfg = abs_settings(tmp_path)
    await sync(cfg, FakeABS())
    async with open_db(cfg.db_path) as conn:
        await add_watch_author(conn, "J. R. R. Tolkien")
        await conn.commit()
    lib = FakeABS()
    lib.add("hobbit", "The Hobbit", ("tolk", "JRR Tolkien"), [])
    for _ in range(2):
        await sync(cfg, lib)
        got = await rows(cfg.db_path, "SELECT a.name, b.title FROM authors a LEFT JOIN books b ON b.author_id = a.id")
        assert [tuple(r.values()) if isinstance(r, dict) else tuple(r) for r in got] == [("J. R. R. Tolkien", "The Hobbit")]


async def test_a_stored_placeholder_in_no_series_is_cleared(tmp_path: Path) -> None:
    cfg = make_settings(tmp_path)
    await seed(cfg.db_path, "Ann Author", "Known", [])
    await execute(cfg, "UPDATE authors SET watch_new_series = 1")
    await execute(cfg, "INSERT INTO books (id, author_id, title, normalized_title, asin, source_provider, release_date) "
                       "SELECT 'p', id, 'Ghost', 'ghost', 'B0GHOST001', 'audible', '2200-01-01' FROM authors")
    fake = FakeAudible()
    fake.add(product("B0GHOST001", "Ghost", "1", author="Ann Author", series_title="Unasked", publisher=PLACEHOLDER))
    await refresh_standalones(settings=cfg, transport=router(fake, covers=False), provider_kwargs=NO_LIMIT, today=TODAY)
    assert await states(cfg) == {}
    assert [s["title"] for s in await rows(cfg.db_path, "SELECT * FROM series")] == ["Known"]


async def test_a_placeholder_that_says_more_keeps_its_title(tmp_path: Path) -> None:
    """Star Force #90 "Gauntlet Wars: Mind Raider" is sold as just "Gauntlet Wars", which is also the
    name of its other series: it must not pass for the owned "Gauntlet Wars: Fateless Victory"."""
    cfg = settings(tmp_path)
    author = "Aer-ki Jyr"
    fake = FakeAudible()
    real = product("REAL", "Gauntlet Wars", "90", series_asin="STAR", series_title="Star Force", author=author)
    real["relationships"].append({"asin": "GAUNT", "relationship_to_product": "parent", "relationship_type": "series",
                                  "sequence": "4", "title": "Gauntlet Wars"})
    fake.add(real)
    fake.add(product("GHOST", "Gauntlet Wars: Mind Raider", "90", series_asin="STAR", series_title="Star Force",
                     author=author, publisher=PLACEHOLDER, release="2200-01-01"))
    fake.add(product("OWNED", "Gauntlet Wars: Fateless Victory", "91", series_asin="STAR", series_title="Star Force",
                     author=author))
    fake.series.update(STAR=("Star Force", ["REAL", "GHOST", "OWNED"]), GAUNT=("Gauntlet Wars", ["REAL"]))
    ids = await seed(cfg.db_path, author, "Star Force",
                     [{"title": "Gauntlet Wars: Fateless Victory", "sequence": "91", "asin": "OWNED"}],
                     audible_series_asin="STAR")
    await add_book(cfg, "raider", "Gauntlet Wars: Mind Raider", "90", ids["series"], asin="GHOST",
                   alt_asins_json='["REAL"]', release_date="2200-01-01")
    await execute(cfg, "INSERT INTO series (id, title, normalized_title, author_id, audible_series_asin) "
                       "VALUES ('g', 'Gauntlet Wars', 'gauntlet wars', ?, 'GAUNT')", (ids["author"],))
    for _ in range(2):
        await catalog(cfg, fake)
        assert await states(cfg) == {"Gauntlet Wars: Fateless Victory": "owned", "Gauntlet Wars: Mind Raider": "missing"}


# -- library syncs that stopped partway -----------------------------------------------------------------


async def test_an_item_listed_twice_is_one_book(tmp_path: Path) -> None:
    cfg = abs_settings(tmp_path)
    lib = FakeABS()
    lib.add("a", "Book One", ("aut1", "Ann Author"), [("ser", "Saga", "1")])
    lib.items *= 2
    await sync(cfg, lib)
    assert await states(cfg) == {"Book One": "owned"}


async def test_a_second_copy_of_a_renamed_book(tmp_path: Path) -> None:
    author = ("aut1", "Ann Author")
    for before, after in (("Wrong Title", "Book One"), ("Book One", "Book One")):  # renamed, or moved to a series
        cfg = abs_settings(tmp_path / before)
        lib = FakeABS()
        lib.add("a", before, author, [("old" if before == after else "ser", "Old" if before == after else "Saga", "1")])
        lib.add("z", "Other", author, [("ser", "Saga", "2")])
        await sync(cfg, lib)
        lib.add("a", after, author, [("ser", "Saga", "1")])
        lib.add("b", after, author, [("ser", "Saga", "1")])
        for _ in range(2):
            await sync(cfg, lib)
            assert await states(cfg) == {"Book One": "owned", "Other": "owned"}
            assert len(await rows(cfg.db_path, "SELECT id FROM books")) == 2
