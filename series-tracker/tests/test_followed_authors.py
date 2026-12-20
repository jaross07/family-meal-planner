"""Followed authors: new books outside any series, edition-safe discovery, word-order title matching."""

from __future__ import annotations

from pathlib import Path

from backend.catalog_sync import sync_catalog
from backend.db import open_db
from backend.discovery import add_watch_author, discover_new_series
from backend.matcher import FUZZY_CROSS_SERIES, strict_title_ratio
from tests.test_session3 import NO_LIMIT, TODAY, FakeAudible, product, rows, router, seed, settings
from tests.test_session4 import SECRET, Upstream, make_client, make_settings

WRITE = {"X-Api-Write-Secret": SECRET}

WIGHT = dict(author="Will Wight", publisher="Hidden Gnome Publishing")

# Will Wight's two parallel Elder Empire series: same release dates, the same words swapped.
ELDER_PAIRS = [
    ("Of Sea and Shadow", "Of Shadow and Sea"),
    ("Of Dawn and Darkness", "Of Darkness and Dawn"),
    ("Of Kings and Killers", "Of Killers and Kings"),
]


def test_word_order_counts_across_series() -> None:
    for sea, shadow in ELDER_PAIRS:
        assert strict_title_ratio(sea, shadow) < FUZZY_CROSS_SERIES, (sea, shadow)
    # Small spelling and spacing differences still match.
    assert strict_title_ratio("Night Hawks", "Nighthawks") >= FUZZY_CROSS_SERIES
    assert strict_title_ratio("The Grey Bastards", "The Gray Bastards") >= FUZZY_CROSS_SERIES


def elder_empire() -> FakeAudible:
    fake = FakeAudible()
    dates = ["2020-02-11", "2020-03-10", "2020-07-07"]
    for i, ((sea, shadow), released) in enumerate(zip(ELDER_PAIRS, dates), start=1):
        fake.add(product(f"SEA{i}", sea, str(i), series_asin="SEA", series_title="The Elder Empire: Sea",
                         release=released, narrators=("Travis Baldree",), **WIGHT))
        fake.add(product(f"SHA{i}", shadow, str(i), series_asin="SHADOW", series_title="The Elder Empire: Shadow",
                         release=released, narrators=("Emily Woo Zeller",), **WIGHT))
    fake.series["SEA"] = ("The Elder Empire: Sea", ["SEA1", "SEA2", "SEA3"])
    fake.series["SHADOW"] = ("The Elder Empire: Shadow", ["SHA1", "SHA2", "SHA3"])
    return fake


async def test_elder_empire_sea_is_not_owned_through_shadow(tmp_path: Path) -> None:
    cfg = settings(tmp_path)
    await seed(cfg.db_path, "Will Wight", "The Elder Empire: Shadow",
               [{"title": "Of Shadow and Sea", "sequence": "1"}], audible_series_asin="SHADOW")
    async with open_db(cfg.db_path) as conn:
        await add_watch_author(conn, "Will Wight")
        await conn.commit()
    fake = elder_empire()
    fake.search_results = lambda params: [fake.products["SEA1"], fake.products["SHA1"]]

    found = await discover_new_series(settings=cfg, transport=router(fake), provider_kwargs=NO_LIMIT, today=TODAY,
                                      recent_days=10_000)
    assert found.series_created == 1
    await sync_catalog(settings=cfg, transport=router(fake), provider_kwargs=NO_LIMIT, today=TODAY, fetch_covers=False)

    books = await rows(cfg.db_path, "SELECT b.title, b.ownership_status, s.title AS series FROM books b "
                                    "JOIN series s ON s.id = b.series_id")
    by_series: dict[str, dict[str, str]] = {}
    for b in books:
        by_series.setdefault(b["series"], {})[b["title"]] = b["ownership_status"]
    assert by_series["The Elder Empire: Sea"] == {
        "Of Sea and Shadow": "missing", "Of Dawn and Darkness": "missing", "Of Kings and Killers": "missing"}
    assert by_series["The Elder Empire: Shadow"] == {
        "Of Shadow and Sea": "owned", "Of Darkness and Dawn": "missing", "Of Killers and Kings": "missing"}


async def test_dramatized_or_split_editions_never_start_a_series(tmp_path: Path) -> None:
    cfg = settings(tmp_path)
    await seed(cfg.db_path, "Drew Hayes", None, [])
    async with open_db(cfg.db_path) as conn:
        await add_watch_author(conn, "Drew Hayes")
        await conn.commit()
    fake = FakeAudible()
    hayes = dict(author="Drew Hayes", release="2026-12-01")
    fake.search_results = lambda params: [
        product("D1", "Year One (2 of 3) [Dramatized Adaptation]", "1", series_asin="SPD",
                series_title="Super Powereds (Dramatized Adaptation)", publisher="GraphicAudio", **hayes),
        product("D2", "Fred, the Vampire Accountant [Dramatized Adaptation]", "1", series_asin="FVA",
                series_title="Fred, the Vampire Accountant", publisher="Audible Studios", **hayes),
        product("D3", "Some Book (Part 1 of 2)", None, publisher="Audible Studios", **hayes),
    ]
    result = await discover_new_series(settings=cfg, transport=router(fake), provider_kwargs=NO_LIMIT, today=TODAY)
    assert result.series_created == 0 and result.standalone_added == 0 and result.alerts == 0
    assert await rows(cfg.db_path, "SELECT * FROM series") == []
    assert await rows(cfg.db_path, "SELECT * FROM books") == []


async def test_followed_author_books_outside_a_series(tmp_path: Path) -> None:
    cfg = make_settings(tmp_path)
    await seed(cfg.db_path, "Will Wight", "Cradle", [{"title": "Unsouled", "sequence": "1", "asin": "CR1"}],
               audible_series_asin="CRADLE")
    async with open_db(cfg.db_path) as conn:
        await add_watch_author(conn, "Will Wight")
        await conn.commit()
    fake = FakeAudible()
    overworld = product("OW1", "Overworld", None, release="2027-03-23", **WIGHT)
    old_one = product("OLD1", "An Old Novella", None, release="2015-05-01", **WIGHT)
    owned_new = product("CR1B", "Unsouled", None, release="2026-12-10", **WIGHT)  # owned, re-listed
    fake.search_results = lambda params: [overworld, old_one, owned_new]

    first = await discover_new_series(settings=cfg, transport=router(fake), provider_kwargs=NO_LIMIT, today=TODAY)
    assert first.standalone_added == 1 and first.alerts == 1 and first.series_created == 0
    stored = await rows(cfg.db_path, "SELECT * FROM books WHERE asin = 'OW1'")
    assert len(stored) == 1 and stored[0]["series_id"] is None and stored[0]["release_status"] == "upcoming"
    assert await rows(cfg.db_path, "SELECT * FROM books WHERE asin = 'OLD1'") == []  # back catalogue
    notes = await rows(cfg.db_path, "SELECT * FROM notifications_log")
    assert [(n["event_type"], n["delivery_status"]) for n in notes] == [("new_announcement", "queued")]
    # Wanted like a series book: on Upcoming and the calendar.
    wanted = {r["asin"]: r for r in await rows(cfg.db_path, "SELECT * FROM v_missing_books")}
    assert wanted["OW1"]["release_status"] == "upcoming" and wanted["OW1"]["series_title"] is None

    again = await discover_new_series(settings=cfg, transport=router(fake), provider_kwargs=NO_LIMIT, today=TODAY)
    assert again.standalone_added == 0 and again.alerts == 0

    followed_id = (await rows(cfg.db_path, "SELECT id FROM authors WHERE name = 'Will Wight'"))[0]["id"]
    _, client = await make_client(cfg, Upstream())
    async with client:
        releases = (await client.get("/api/authors/releases")).json()
        followed = (await client.get("/api/authors/followed")).json()
        stats = (await client.get("/api/dashboard/stats")).json()
        upcoming = (await client.get("/api/books/upcoming")).json()
        ics = (await client.get("/calendar/cal-token-abc.ics")).text
        await client.put("/api/authors/bulk", json={"ids": [followed_id], "changes": {"watch_new_series": False}},
                         headers=WRITE)
        after_unfollow = (await client.get("/api/books/upcoming")).json()
    assert [b["title"] for b in releases] == ["Overworld"] and releases[0]["series_title"] is None
    assert [a["name"] for a in followed] == ["Will Wight"] and followed[0]["owned_count"] == 1
    assert stats["authors_followed"] == 1
    assert "Overworld" in [b["title"] for b in upcoming]
    assert "SUMMARY:Overworld by Will Wight" in ics.replace("\r\n ", "")
    assert "Overworld" not in [b["title"] for b in after_unfollow]  # unfollowed: no longer wanted
    async with open_db(cfg.db_path) as conn:
        await add_watch_author(conn, "Will Wight")
        await conn.commit()

    # Audible later puts it in a series: the same row moves into the new series, no second alert.
    fake.search_results = lambda params: [
        product("OW1", "Overworld", "1", series_asin="OWS", series_title="Overworld", release="2027-03-23", **WIGHT)]
    moved = await discover_new_series(settings=cfg, transport=router(fake), provider_kwargs=NO_LIMIT, today=TODAY)
    assert moved.series_created == 1 and moved.alerts == 0
    stored = await rows(cfg.db_path, "SELECT b.*, s.title AS series FROM books b JOIN series s ON s.id = b.series_id "
                                     "WHERE b.asin = 'OW1'")
    assert len(stored) == 1 and stored[0]["series"] == "Overworld"
    assert len(await rows(cfg.db_path, "SELECT * FROM books WHERE asin = 'OW1'")) == 1
    launch = await rows(cfg.db_path, "SELECT * FROM notifications_log WHERE event_type = 'new_series_launch'")
    assert [n["delivery_status"] for n in launch] == ["suppressed"]


async def test_author_page_lists_series_and_books_outside_a_series(tmp_path: Path) -> None:
    cfg = make_settings(tmp_path)
    ids = await seed(cfg.db_path, "Will Wight", "Cradle", [{"title": "Unsouled", "sequence": "1", "asin": "CR1"}],
                     audible_series_asin="CRADLE")
    async with open_db(cfg.db_path) as conn:
        await add_watch_author(conn, "Will Wight")
        await conn.commit()
    fake = FakeAudible()
    fake.search_results = lambda params: [product("OW1", "Overworld", None, release="2027-03-23", **WIGHT)]
    await discover_new_series(settings=cfg, transport=router(fake), provider_kwargs=NO_LIMIT, today=TODAY)

    _, client = await make_client(cfg, Upstream())
    async with client:
        page = (await client.get(f"/api/authors/{ids['author']}")).json()
        assert (await client.get("/api/authors/nobody")).status_code == 404
    assert page["name"] == "Will Wight" and page["watch_new_series"] == 1
    assert [(s["title"], s["owned_count"], s["tracking_mode"]) for s in page["series"]] == [("Cradle", 1, "full_series")]
    books = {b["title"]: b for b in page["books"]}
    assert books["Unsouled"]["series_id"] == ids["series"] and books["Unsouled"]["ownership_status"] == "owned"
    assert books["Overworld"]["series_id"] is None and books["Overworld"]["wanted"] == 1


async def test_catalog_job_fills_in_a_newly_found_series(tmp_path: Path, monkeypatch) -> None:
    from backend import jobs
    from backend.discovery import DiscoveryResult

    synced: list[list[str] | None] = []

    async def fake_sync(**kwargs):
        synced.append(kwargs.get("series_ids"))
        return type("R", (), {"status": "success", "series_processed": 0, "series_failed": 0, "new_missing": 0})()

    async def fake_discover(**kwargs):
        return DiscoveryResult(series_created=1, new_series_ids=["s-new"])

    async def same(cfg):
        return cfg

    monkeypatch.setattr(jobs, "sync_catalog", fake_sync)
    monkeypatch.setattr(jobs, "discover_new_series", fake_discover)
    monkeypatch.setattr(jobs, "resolve_settings", same)
    await jobs.job_catalog_sync(settings(tmp_path))
    assert synced == [None, ["s-new"]]
