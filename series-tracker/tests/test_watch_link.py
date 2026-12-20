"""Track a book from a pasted Audible/Amazon link (Justin, December 20, 2026)."""

from __future__ import annotations

import asyncio
from pathlib import Path

import httpx
import pytest

from backend.db import init_db, open_db
from backend.main import create_app
from backend.watch_link import LinkError, asin_from_link, refresh_standalones
from tests.test_session3 import NO_LIMIT, TODAY, FakeAudible, product, rows, router, seed
from tests.test_session4 import SECRET, make_settings

WRITE = {"X-Api-Write-Secret": SECRET}
LIFESTEAL = "https://www.audible.com/pd/1-Lifesteal-Volume-5-A-LitRPG-Adventure-Audiobook/B0HW9GV2SG"


@pytest.mark.parametrize("text, asin", [
    (LIFESTEAL, "B0HW9GV2SG"),
    (LIFESTEAL + "?ref_pageloadid=abc&pf_rd_p=x", "B0HW9GV2SG"),
    ("https://www.audible.co.uk/pd/B0HW9GV2SG", "B0HW9GV2SG"),
    ("audible.com/pd/Overworld-Audiobook/B0FAKE0001", "B0FAKE0001"),
    ("https://www.amazon.com/Overworld-Will-Wight/dp/B0FAKE0001/ref=sr_1_1", "B0FAKE0001"),
    ("https://www.amazon.com/gp/product/B0FAKE0001", "B0FAKE0001"),
    ("https://www.audible.com/webplayer?asin=B0FAKE0001", "B0FAKE0001"),
    ("b0hw9gv2sg", "B0HW9GV2SG"),
])
def test_asin_from_link(text: str, asin: str) -> None:
    assert asin_from_link(text) == asin


@pytest.mark.parametrize("text", [
    "https://evil.example.com/pd/B0HW9GV2SG",
    "https://www.audible.com.evil.example/pd/B0HW9GV2SG",
    "https://www.audible.com/series/1-Lifesteal-Audiobooks/",
    "not a link at all",
])
def test_asin_from_link_refuses(text: str) -> None:
    with pytest.raises(LinkError):
        asin_from_link(text)


def lifesteal() -> FakeAudible:
    fake = FakeAudible()
    blaise = dict(author="Robert Blaise", series_asin="B0F8QMLV9T", series_title="1% Lifesteal",
                  narrators=("Daniel Wisniewski",), publisher="Podium Audio")
    for i in range(1, 5):
        fake.add(product(f"B0LS00000{i}", f"1% Lifesteal (Volume {i})", str(i), release=f"2025-0{i}-01", **blaise))
    fake.add(product("B0HW9GV2SG", "1% Lifesteal (Volume 5): A LitRPG Adventure", "5", release="2027-01-06", **blaise))
    fake.series["B0F8QMLV9T"] = ("1% Lifesteal", [f"B0LS00000{i}" for i in range(1, 5)] + ["B0HW9GV2SG"])
    fake.add(product("B0FAKE0001", "Overworld", None, author="Will Wight", release="2027-03-23",
                     narrators=("Travis Baldree",), publisher="Hidden Gnome Publishing"))
    return fake


async def _client(cfg, fake: FakeAudible):
    await init_db(cfg.db_path)
    app = create_app(cfg, start_scheduler=False, transport=router(fake, covers=False))
    return app, httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://tracker")


async def test_link_to_a_series_book_tracks_the_series(tmp_path: Path) -> None:
    cfg = make_settings(tmp_path)
    await seed(cfg.db_path, "Robert Blaise", "1% Lifesteal",
               [{"title": f"1% Lifesteal (Volume {i})", "sequence": str(i)} for i in range(1, 5)])
    app, client = await _client(cfg, lifesteal())
    async with client:
        assert (await client.post("/api/watchlist/link", json={"link": LIFESTEAL})).status_code == 401
        resp = await client.post("/api/watchlist/link", json={"link": LIFESTEAL}, headers=WRITE)
        assert resp.status_code == 201, resp.text
        body = resp.json()
        assert body["kind"] == "series" and body["series_title"] == "1% Lifesteal" and body["owned"] is False
        await asyncio.gather(*app.state.background)
        upcoming = (await client.get("/api/books/upcoming")).json()
    assert [b["title"] for b in upcoming] == ["1% Lifesteal (Volume 5): A LitRPG Adventure"]
    series = await rows(cfg.db_path, "SELECT * FROM series")
    assert len(series) == 1 and series[0]["audible_series_asin"] == "B0F8QMLV9T" and series[0]["last_synced_at"]
    owned = await rows(cfg.db_path, "SELECT count(*) n FROM books WHERE ownership_status = 'owned'")
    assert owned[0]["n"] == 4  # volumes 1-4 stay owned, no duplicates


async def test_link_to_a_book_with_no_series_watches_the_book(tmp_path: Path) -> None:
    cfg = make_settings(tmp_path)
    app, client = await _client(cfg, lifesteal())
    async with client:
        resp = await client.post("/api/watchlist/link", json={"link": "https://www.audible.com/pd/B0FAKE0001"},
                                 headers=WRITE)
        assert resp.status_code == 201, resp.text
        body = resp.json()
        assert body["kind"] == "book" and body["series_id"] is None
        upcoming = (await client.get("/api/books/upcoming")).json()
        assert [b["title"] for b in upcoming] == ["Overworld"] and upcoming[0]["watched"] == 1
        authors = await rows(cfg.db_path, "SELECT watch_new_series FROM authors")
        assert authors == [{"watch_new_series": 0}]  # the author is not followed
        off = await client.put(f"/api/books/{body['book_id']}/watch", json={"watched": False}, headers=WRITE)
        assert off.status_code == 200
        assert (await client.get("/api/books/upcoming")).json() == []
        bad = await client.post("/api/watchlist/link", json={"link": "https://www.audible.com/pd/B0NOPE0001"},
                                headers=WRITE)
        assert bad.status_code == 404 and "Audible" in bad.json()["detail"]
        junk = await client.post("/api/watchlist/link", json={"link": "https://example.com/x/y"}, headers=WRITE)
        assert junk.status_code == 422


async def test_nightly_refresh_moves_a_watched_book_into_its_new_series(tmp_path: Path) -> None:
    cfg = make_settings(tmp_path)
    fake = lifesteal()
    app, client = await _client(cfg, fake)
    async with client:
        await client.post("/api/watchlist/link", json={"link": "B0FAKE0001"}, headers=WRITE)
    fake.products["B0FAKE0001"]["release_date"] = "2027-04-06"  # slipped
    result = await refresh_standalones(settings=cfg, transport=router(fake, covers=False),
                                       provider_kwargs=NO_LIMIT, today=TODAY)
    assert result.checked == 1 and result.dates_changed == 1
    book = (await rows(cfg.db_path, "SELECT * FROM books WHERE asin = 'B0FAKE0001'"))[0]
    assert book["release_date"] == "2027-04-06" and book["series_id"] is None

    fake.add(product("B0FAKE0001", "Overworld", "1", author="Will Wight", release="2027-04-06",
                     series_asin="OWS", series_title="Overworld", publisher="Hidden Gnome Publishing"))
    result = await refresh_standalones(settings=cfg, transport=router(fake, covers=False),
                                       provider_kwargs=NO_LIMIT, today=TODAY)
    assert result.moved_to_series == 1 and len(result.new_series_ids) == 1
    moved = await rows(cfg.db_path, "SELECT b.id, s.title FROM books b JOIN series s ON s.id = b.series_id "
                                    "WHERE b.asin = 'B0FAKE0001'")
    assert [m["title"] for m in moved] == ["Overworld"]
    assert len(await rows(cfg.db_path, "SELECT id FROM books WHERE asin = 'B0FAKE0001'")) == 1
    async with open_db(cfg.db_path) as conn:
        cur = await conn.execute("SELECT count(*) FROM v_missing_books WHERE asin = 'B0FAKE0001'")
        assert (await cur.fetchone())[0] == 1
        await cur.close()
