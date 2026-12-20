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
    app = create_app(cfg.model_copy(update={"LOGIN_REQUIRED": False}), start_scheduler=False,
                     transport=router(fake, covers=False))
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


# -- Hardcover and Goodreads links ----------------------------------------------------------------

from backend.watch_link import parse_link  # noqa: E402

GOODREADS_PAGE = """<html><head><meta property="og:title" content="Overworld">
<script type="application/ld+json">{"@context":"https://schema.org","@type":"Book","name":"Overworld (Overworld, #1)",
"author":[{"@type":"Person","name":"Will Wight"}],"isbn":"9781234567897"}</script></head></html>"""


@pytest.mark.parametrize("text, kind, value", [
    ("https://hardcover.app/books/overworld", "hardcover", "overworld"),
    ("https://hardcover.app/books/1-lifesteal-volume-5/editions/123", "hardcover", "1-lifesteal-volume-5"),
    ("https://www.goodreads.com/book/show/218591717-overworld", "goodreads", "218591717"),
    ("https://www.goodreads.com/en/book/show/218591717.Overworld", "goodreads", "218591717"),
    (LIFESTEAL, "asin", "B0HW9GV2SG"),
])
def test_parse_link(text: str, kind: str, value: str) -> None:
    link = parse_link(text)
    assert (link.kind, link.value) == (kind, value)


def test_parse_link_refuses_non_book_pages() -> None:
    for text in ("https://hardcover.app/authors/will-wight", "https://www.goodreads.com/author/show/123.Will"):
        with pytest.raises(LinkError):
            parse_link(text)


def lookup_router(fake: FakeAudible, hardcover_book: dict | None, goodreads: tuple[int, str]) -> httpx.MockTransport:
    audible = router(fake, covers=False)

    def handle(request: httpx.Request) -> httpx.Response:
        host = request.url.host
        if host == "api.hardcover.app":
            return httpx.Response(200, json={"data": {"books": [hardcover_book] if hardcover_book else []}})
        if host.endswith("goodreads.com"):
            return httpx.Response(goodreads[0], text=goodreads[1])
        return audible.handle_request(request)

    return httpx.MockTransport(handle)


def with_search(fake: FakeAudible) -> FakeAudible:
    def search(params: dict[str, str]) -> list[dict]:
        words = (params.get("keywords") or "").lower()
        return [p for p in fake.products.values() if p["title"].lower().split(" (")[0].split(":")[0] in words]
    fake.search_results = search
    fake.add(product("B0DRAMA001", "Overworld [Dramatized Adaptation]", None, author="Will Wight",
                     release="2027-05-01", publisher="GraphicAudio"))
    return fake


async def _post(cfg, transport, link: str) -> httpx.Response:
    await init_db(cfg.db_path)
    app = create_app(cfg.model_copy(update={"LOGIN_REQUIRED": False}), start_scheduler=False, transport=transport)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://tracker") as client:
        resp = await client.post("/api/watchlist/link", json={"link": link}, headers=WRITE)
        await asyncio.gather(*app.state.background)
    return resp


async def test_hardcover_link_uses_the_audio_edition_asin(tmp_path: Path) -> None:
    cfg = make_settings(tmp_path, HARDCOVER_API_KEY="hc-key")
    hc = {"id": 9, "title": "1% Lifesteal 5", "contributions": [{"author": {"name": "Robert Blaise"}, "contribution": None}],
          "editions": [{"id": 1, "asin": "B0HW9GV2SG", "edition_format": "Audible"}]}
    resp = await _post(cfg, lookup_router(lifesteal(), hc, (404, "")), "https://hardcover.app/books/1-lifesteal-5")
    assert resp.status_code == 201, resp.text
    assert resp.json()["asin"] == "B0HW9GV2SG" and resp.json()["kind"] == "series"


async def test_hardcover_link_without_audio_edition_searches_audible(tmp_path: Path) -> None:
    cfg = make_settings(tmp_path, HARDCOVER_API_KEY="hc-key")
    hc = {"id": 9, "title": "Overworld", "contributions": [{"author": {"name": "Will Wight"}, "contribution": None}],
          "editions": []}
    resp = await _post(cfg, lookup_router(with_search(lifesteal()), hc, (404, "")), "https://hardcover.app/books/overworld")
    assert resp.status_code == 201, resp.text
    assert resp.json()["asin"] == "B0FAKE0001" and resp.json()["kind"] == "book"  # not the dramatized one


async def test_hardcover_link_needs_the_key(tmp_path: Path) -> None:
    cfg = make_settings(tmp_path)
    resp = await _post(cfg, lookup_router(lifesteal(), None, (404, "")), "https://hardcover.app/books/overworld")
    assert resp.status_code == 422 and "Hardcover" in resp.json()["detail"]


async def test_goodreads_link_reads_the_page(tmp_path: Path) -> None:
    cfg = make_settings(tmp_path)
    resp = await _post(cfg, lookup_router(with_search(lifesteal()), None, (200, GOODREADS_PAGE)),
                       "https://www.goodreads.com/book/show/218591717-overworld")
    assert resp.status_code == 201, resp.text
    assert resp.json()["asin"] == "B0FAKE0001"


async def test_goodreads_blocked_falls_back_to_the_link_title(tmp_path: Path) -> None:
    cfg = make_settings(tmp_path)
    resp = await _post(cfg, lookup_router(with_search(lifesteal()), None, (403, "denied")),
                       "https://www.goodreads.com/book/show/218591717-overworld")
    # Matched by title alone (no author known): shown for confirmation, nothing tracked yet.
    assert resp.status_code == 200, resp.text
    assert resp.json() == {"kind": "confirm", "asin": "B0FAKE0001", "title": "Overworld", "authors": ["Will Wight"],
                           "series_title": None}
    assert await rows(cfg.db_path, "SELECT * FROM books") == []
    nothing = await _post(cfg, lookup_router(with_search(lifesteal()), None, (403, "denied")),
                          "https://www.goodreads.com/book/show/1-some-other-book")
    assert nothing.status_code == 404 and "Audible" in nothing.json()["detail"]


def test_goodreads_page_title_drops_the_series_suffix() -> None:
    from backend.providers.goodreads import parse_page
    page = parse_page(GOODREADS_PAGE)
    assert page is not None and page.title == "Overworld" and page.authors == ["Will Wight"]
    assert parse_page('<meta property="og:title" content="Cradle: Volume One (Cradle, #1-3)">').title == "Cradle: Volume One"
    assert parse_page("<html></html>") is None


async def test_nightly_refresh_leaves_an_ignored_series_alone(tmp_path: Path) -> None:
    cfg = make_settings(tmp_path)
    fake = lifesteal()
    app, client = await _client(cfg, fake)
    async with client:
        await client.post("/api/watchlist/link", json={"link": "B0FAKE0001"}, headers=WRITE)
    async with open_db(cfg.db_path) as conn:
        author = (await (await conn.execute("SELECT id FROM authors WHERE name = 'Will Wight'")).fetchone())["id"]
        await conn.execute("INSERT INTO series (id, title, normalized_title, author_id, audible_series_asin, tracking_mode) "
                           "VALUES ('ign', 'Overworld', 'overworld', ?, 'OWS', 'ignored')", (author,))
        await conn.commit()
    fake.add(product("B0FAKE0001", "Overworld", "1", author="Will Wight", release="2027-03-23",
                     series_asin="OWS", series_title="Overworld", publisher="Hidden Gnome Publishing"))
    result = await refresh_standalones(settings=cfg, transport=router(fake, covers=False),
                                       provider_kwargs=NO_LIMIT, today=TODAY)
    assert result.moved_to_series == 0
    assert (await rows(cfg.db_path, "SELECT tracking_mode FROM series WHERE id = 'ign'")) == [{"tracking_mode": "ignored"}]


async def test_hardcover_dramatized_audio_edition_prefers_the_regular_one(tmp_path: Path) -> None:
    cfg = make_settings(tmp_path, HARDCOVER_API_KEY="hc-key")
    hc = {"id": 9, "title": "Overworld", "contributions": [{"author": {"name": "Will Wight"}, "contribution": None}],
          "editions": [{"id": 2, "asin": "B0DRAMA001", "edition_format": "Audible"}]}
    resp = await _post(cfg, lookup_router(with_search(lifesteal()), hc, (404, "")), "https://hardcover.app/books/overworld")
    assert resp.status_code == 201, resp.text
    assert resp.json()["asin"] == "B0FAKE0001"


def test_short_titles() -> None:
    from backend.watch_link import _short_titles
    assert _short_titles("The Hobbit, or There and Back Again") == ["The Hobbit, or There and Back Again", "The Hobbit"]
    assert _short_titles("Piranesi: A Novel") == ["Piranesi: A Novel", "Piranesi"]
    assert _short_titles("Overworld") == ["Overworld"]


async def test_goodreads_long_title_retries_the_short_form(tmp_path: Path) -> None:
    cfg = make_settings(tmp_path)
    fake = lifesteal()
    fake.add(product("B0HOBBIT01", "The Hobbit", None, author="J.R.R. Tolkien", release="2012-09-20",
                     publisher="Recorded Books"))
    fake.add(product("B0HOBBIT02", "The Hobbit [Dramatised]", None, author="J.R.R. Tolkien", release="2001-01-01",
                     publisher="BBC"))
    fake.search_results = lambda params: [p for p in fake.products.values() if "hobbit" in p["title"].lower()] \
        if (params.get("keywords") or "").lower().startswith("the hobbit") else []
    page = GOODREADS_PAGE.replace("Overworld (Overworld, #1)", "The Hobbit, or There and Back Again").replace(
        "Will Wight", "J.R.R. Tolkien")
    resp = await _post(cfg, lookup_router(fake, None, (200, page)), "https://www.goodreads.com/book/show/5907.The_Hobbit")
    assert resp.status_code == 201, resp.text
    assert resp.json()["asin"] == "B0HOBBIT01"


async def test_hardcover_prefers_the_oldest_audio_edition(tmp_path: Path) -> None:
    cfg = make_settings(tmp_path, HARDCOVER_API_KEY="hc-key")
    fake = lifesteal()
    fake.add(product("B0PIRA2020", "Piranesi", None, author="Susanna Clarke", release="2020-09-15", publisher="Bloomsbury"))
    fake.add(product("B0PIRA2026", "Piranesi", None, author="Susanna Clarke", release="2026-07-03", publisher="Bloomsbury"))
    hc = {"id": 9, "title": "Piranesi", "contributions": [{"author": {"name": "Susanna Clarke"}, "contribution": None}],
          "editions": [{"id": 2, "asin": "B0PIRA2026", "release_date": "2026-07-03"},
                       {"id": 1, "asin": "B0PIRA2020", "release_date": "2020-09-15"}]}
    resp = await _post(cfg, lookup_router(fake, hc, (404, "")), "https://hardcover.app/books/piranesi")
    assert resp.status_code == 201, resp.text
    assert resp.json()["asin"] == "B0PIRA2020"
