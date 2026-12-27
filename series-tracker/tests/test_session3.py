"""Offline tests for Session 3: matcher, catalog sync, narrator scan, discovery, covers, FTS."""

from __future__ import annotations

import json
import uuid
from datetime import date
from pathlib import Path
from typing import Any, Callable

import httpx
import pytest

from backend.catalog_sync import sync_catalog
from backend.config import Settings
from backend.covers import cover_host_allowed
from backend.db import init_db, open_db
from backend.discovery import add_watch_author, add_watch_series, discover_new_series, scan_followed_narrators
from backend.matcher import classify_release, clean_title, title_ratio
from backend.normalize import normalize_text, parse_sequence

TODAY = date(2026, 12, 19)
NO_LIMIT = {"rate_limiter": None}


# -- helpers ------------------------------------------------------------------------------------


def _json(data: Any, status: int = 200) -> httpx.Response:
    return httpx.Response(status, json=data)


def product(asin: str, title: str, seq: str | None = None, series_asin: str = "SER", series_title: str = "Dungeon Crawler Carl",
            release: str = "2020-01-01", narrators: tuple[str, ...] = ("Jeff Hays",), author: str = "Matt Dinniman",
            publisher: str = "Soundbooth Theater", **extra: Any) -> dict[str, Any]:
    p: dict[str, Any] = {
        "asin": asin, "title": title, "authors": [{"asin": "AUTH1", "name": author}],
        "narrators": [{"name": n} for n in narrators], "publisher_name": publisher, "release_date": release,
        "language": "english", "format_type": "unabridged",
        "product_images": {"500": f"https://m.media-amazon.com/images/{asin}.jpg"},
    }
    if seq is not None:
        p["relationships"] = [{"asin": series_asin, "relationship_to_product": "parent",
                               "relationship_type": "series", "sequence": seq, "title": series_title}]
    p.update(extra)
    return p


class FakeAudible:
    """Routes the Audible catalog endpoints the sync uses to an in-memory catalogue."""

    def __init__(self) -> None:
        self.products: dict[str, dict[str, Any]] = {}
        self.series: dict[str, tuple[str, list[str]]] = {}  # series asin -> (title, child asins)
        self.searches: list[dict[str, str]] = []
        self.search_results: Callable[[dict[str, str]], list[dict[str, Any]]] = lambda params: []
        self.fail = False

    def add(self, p: dict[str, Any]) -> None:
        self.products[p["asin"]] = p

    def __call__(self, request: httpx.Request) -> httpx.Response:
        if self.fail:
            return _json({}, 500)
        path = request.url.path
        params = dict(request.url.params)
        if path.endswith("/catalog/products"):
            if "asins" in params:
                found = [self.products[a] for a in params["asins"].split(",") if a in self.products]
                return _json({"products": found})
            self.searches.append(params)
            results = self.search_results(params)
            return _json({"products": results, "total_results": len(results)})
        asin = path.rsplit("/", 1)[-1]
        if asin in self.series:
            title, children = self.series[asin]
            rels = [{"asin": c, "relationship_to_product": "child", "relationship_type": "series",
                     "sequence": self._seq(c, asin), "sort": self._seq(c, asin)} for c in children]
            return _json({"product": {"asin": asin, "title": title, "relationships": rels}})
        if asin in self.products:
            return _json({"product": self.products[asin]})
        return _json({}, 404)

    def _seq(self, child: str, series_asin: str) -> str | None:
        for rel in self.products[child].get("relationships", []):
            if rel["asin"] == series_asin:
                return rel.get("sequence")
        return None


def router(audible: FakeAudible, hardcover: Callable[[httpx.Request], httpx.Response] | None = None,
           covers: bool = True) -> httpx.MockTransport:
    def handle(request: httpx.Request) -> httpx.Response:
        host = request.url.host
        if host.startswith("api.audible"):
            return audible(request)
        if host == "api.hardcover.app" and hardcover is not None:
            return hardcover(request)
        if host == "m.media-amazon.com" and covers:
            return httpx.Response(200, content=b"\xff\xd8jpeg", headers={"content-type": "image/jpeg"})
        if host in ("provider.vito0912.de", "meta.audiosilo.app"):
            return _json({"matches": []})
        return _json({}, 404)

    return httpx.MockTransport(handle)


def settings(tmp_path: Path, **extra: Any) -> Settings:
    values = dict(_env_file=None, AUDIBLE_REGIONS="us", SQLITE_DB_PATH=str(tmp_path / "data" / "tracker.db"),
                  HARDCOVER_API_KEY="", GOOGLE_BOOKS_API_KEY="")
    values.update(extra)
    return Settings(**values)


async def seed(db: Path, author: str, series: str | None, books: list[dict[str, Any]], **series_cols: Any) -> dict[str, str]:
    """Insert an author, a series and ABS-owned books the way the Session 1 ABS sync does."""
    await init_db(db)
    ids = {"author": str(uuid.uuid4()), "series": str(uuid.uuid4())}
    async with open_db(db) as conn:
        await conn.execute("INSERT INTO authors (id, name, normalized_name) VALUES (?, ?, ?)",
                           (ids["author"], author, normalize_text(author)))
        if series:
            cols = {"id": ids["series"], "title": series, "normalized_title": normalize_text(series),
                    "author_id": ids["author"], **series_cols}
            await conn.execute(
                f"INSERT INTO series ({', '.join(cols)}) VALUES ({', '.join('?' for _ in cols)})", tuple(cols.values())
            )
        for b in books:
            seq_num, omni, start, end = parse_sequence(b.get("sequence"))
            book_id = b.get("id") or str(uuid.uuid4())
            ids[b["title"]] = book_id
            await conn.execute(
                """
                INSERT INTO books (id, series_id, author_id, title, normalized_title, sequence, sequence_num,
                    is_omnibus, omnibus_start, omnibus_end, asin, publisher, source_provider, ownership_status,
                    abs_item_id)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'abs', 'owned', ?)
                """,
                (book_id, ids["series"] if series and b.get("in_series", True) else None, ids["author"], b["title"],
                 normalize_text(b["title"]), b.get("sequence"), seq_num, int(omni), start, end, b.get("asin"),
                 b.get("publisher"), f"abs-{book_id}"),
            )
        await conn.commit()
    return ids


async def rows(db: Path, sql: str, params: tuple[Any, ...] = ()) -> list[dict[str, Any]]:
    async with open_db(db) as conn:
        cursor = await conn.execute(sql, params)
        result = [dict(r) for r in await cursor.fetchall()]
        await cursor.close()
    return result


def dcc_catalogue() -> FakeAudible:
    fake = FakeAudible()
    fake.add(product("A1", "Dungeon Crawler Carl", "1"))
    fake.add(product("A2", "Carl's Doomsday Scenario", "2"))
    fake.add(product("A25", "The Butcher's Masquerade Interlude", "2.5"))
    fake.add(product("A3", "The Dungeon Anarchist's Cookbook", "3"))
    fake.add(product("A4", "The Gate of the Feral Gods", "4", release="2027-03-01"))
    fake.add(product("A5", "Book Five Untitled", "5", release="2100-01-01"))
    fake.series["SER"] = ("Dungeon Crawler Carl", ["A1", "A2", "A25", "A3", "A4", "A5"])
    return fake


# -- pure helpers -------------------------------------------------------------------------------


def test_clean_title_and_ratio() -> None:
    assert clean_title("The Way of Kings (Unabridged)") == "way of kings"
    assert clean_title("Mistborn: The Final Empire") == "mistborn"
    assert clean_title("Book II") == "book 2" or clean_title("Book II") == "2"
    assert clean_title("Rocket Science III") == "rocket science 3"
    assert clean_title("I, Robot") == "i robot"  # a lone "I" is not a numeral
    assert title_ratio("The Dungeon Anarchist's Cookbook", "Dungeon Anarchists Cookbook (Unabridged)") >= 0.88
    assert title_ratio("Carl's Doomsday Scenario", "The Gate of the Feral Gods") < 0.5


def test_series_name_matching_is_strict() -> None:
    from backend.catalog_sync import series_name_matches

    assert series_name_matches("The Stormlight Archive", "Stormlight Archive")
    assert series_name_matches("Red Rising Saga", "Red Rising")
    assert series_name_matches("Mother of Learning", "Mother of Learning (Unabridged)")
    assert series_name_matches("Dungeon Crawler Carl", "Dungeon Crawlr Carl")  # small typo
    assert not series_name_matches("Dungeon Crawler Carl", "Carl")
    assert not series_name_matches("The Expanse", "The Expanse Novellas")
    assert not series_name_matches("Cradle", "Cradle Short Stories")


def test_classify_release() -> None:
    assert classify_release(None, TODAY) == "released"
    assert classify_release("2026-12-19", TODAY) == "released"
    assert classify_release("2026-12-20", TODAY) == "upcoming"
    assert classify_release("2100-01-01", TODAY) == "tba"


# -- catalog sync -------------------------------------------------------------------------------


async def test_catalog_sync_first_run_matches_buckets_and_suppresses(tmp_path: Path) -> None:
    cfg = settings(tmp_path)
    ids = await seed(cfg.db_path, "Matt Dinniman", "Dungeon Crawler Carl", [
        {"title": "Dungeon Crawler Carl", "sequence": "1", "asin": "A1"},
        {"title": "Dungeon Anarchists Cookbook (Unabridged)", "sequence": "3"},  # no ASIN -> fuzzy
    ])
    fake = dcc_catalogue()
    result = await sync_catalog(settings=cfg, transport=router(fake), provider_kwargs=NO_LIMIT, today=TODAY,
                                with_deals=False)
    assert result.status == "success" and result.series_processed == 1

    series = (await rows(cfg.db_path, "SELECT * FROM series"))[0]
    assert series["audible_series_asin"] == "SER" and series["last_synced_at"] is not None

    books = {r["title"]: r for r in await rows(cfg.db_path, "SELECT * FROM books")}
    assert len(books) == 6  # A1 merged into the owned row, A3 fuzzy-merged, 4 inserted
    owned3 = books["Dungeon Anarchists Cookbook (Unabridged)"]
    assert owned3["ownership_status"] == "owned" and owned3["asin"] == "A3" and owned3["match_confidence"] == "fuzzy"
    assert books["Dungeon Crawler Carl"]["release_date"] == "2020-01-01"
    assert books["Carl's Doomsday Scenario"]["ownership_status"] == "missing"
    assert books["The Gate of the Feral Gods"]["release_status"] == "upcoming"
    assert books["Book Five Untitled"]["release_status"] == "tba"

    missing = {r["title"]: r["release_status"] for r in await rows(cfg.db_path, "SELECT * FROM v_missing_books")}
    assert missing == {"Carl's Doomsday Scenario": "released", "The Butcher's Masquerade Interlude": "released",
                       "The Gate of the Feral Gods": "upcoming", "Book Five Untitled": "tba"}

    # First sync of an empty catalogue: everything suppressed, one digest queued instead.
    notes = await rows(cfg.db_path, "SELECT event_type, delivery_status FROM notifications_log")
    assert {n["delivery_status"] for n in notes if n["event_type"] != "digest"} == {"suppressed"}
    digests = [n for n in notes if n["event_type"] == "digest"]
    assert digests == [{"event_type": "digest", "delivery_status": "queued"}]

    history = await rows(cfg.db_path, "SELECT * FROM release_date_history WHERE book_id = ?",
                         (books["The Gate of the Feral Gods"]["id"],))
    assert history[0]["old_date"] is None and history[0]["new_date"] == "2027-03-01"
    tba_history = await rows(cfg.db_path, "SELECT new_date FROM release_date_history WHERE book_id = ?",
                             (books["Book Five Untitled"]["id"],))
    assert tba_history == [{"new_date": None}]  # placeholder dates are stored as "TBA"

    narrators = await rows(cfg.db_path, "SELECT count(*) AS n FROM book_narrators")
    assert narrators[0]["n"] == 6
    hits = await rows(cfg.db_path, "SELECT entity_type FROM search_fts WHERE search_fts MATCH 'doomsday'")
    assert hits == [{"entity_type": "book"}]
    assert result.covers_cached == 4
    assert (cfg.covers_dir / f"{books['Carl' + chr(39) + 's Doomsday Scenario']['id']}.jpg").exists()

    # Novella toggle hides 2.5 from the missing view.
    async with open_db(cfg.db_path) as conn:
        await conn.execute("UPDATE series SET include_novellas = 0 WHERE id = ?", (ids["series"],))
        await conn.commit()
    titles = {r["title"] for r in await rows(cfg.db_path, "SELECT title FROM v_missing_books")}
    assert "The Butcher's Masquerade Interlude" not in titles


async def test_second_sync_slip_and_new_volume_alert(tmp_path: Path) -> None:
    cfg = settings(tmp_path)
    await seed(cfg.db_path, "Matt Dinniman", "Dungeon Crawler Carl", [
        {"title": "Dungeon Crawler Carl", "sequence": "1", "asin": "A1"}])
    fake = dcc_catalogue()
    await sync_catalog(settings=cfg, transport=router(fake), provider_kwargs=NO_LIMIT, today=TODAY, with_deals=False)

    fake.products["A4"]["release_date"] = "2027-05-01"  # slip
    fake.products["A5"]["release_date"] = "2027-09-01"  # TBA gets a date
    fake.add(product("A6", "This Inevitable Ruin", "6", release="2028-01-01"))
    fake.series["SER"][1].append("A6")
    async with open_db(cfg.db_path) as conn:
        await conn.execute("UPDATE series SET next_sync_after = NULL")
        await conn.commit()
    await sync_catalog(settings=cfg, transport=router(fake), provider_kwargs=NO_LIMIT, today=TODAY, with_deals=False)

    queued = {(n["event_type"], n["dedupe_key"].split(":")[-1]) for n in
              await rows(cfg.db_path, "SELECT * FROM notifications_log WHERE delivery_status = 'queued'")}
    assert ("date_changed", "2027-05-01") in queued
    assert ("date_assigned", "2027-09-01") in queued
    assert any(kind == "new_announcement" for kind, _ in queued)
    slips = await rows(cfg.db_path, """
        SELECT count(*) AS n FROM release_date_history h JOIN books b ON b.id = h.book_id
        WHERE b.asin = 'A4' AND h.old_date IS NOT NULL""")
    assert slips[0]["n"] == 1


async def test_back_catalogue_date_tidy_up_is_history_only(tmp_path: Path) -> None:
    cfg = settings(tmp_path)
    await seed(cfg.db_path, "Matt Dinniman", "Dungeon Crawler Carl", [
        {"title": "Dungeon Crawler Carl", "sequence": "1", "asin": "A1"}])
    fake = dcc_catalogue()
    await sync_catalog(settings=cfg, transport=router(fake), provider_kwargs=NO_LIMIT, today=TODAY)
    fake.products["A2"]["release_date"] = "2020-01-03"  # released title, date tidied by two days
    async with open_db(cfg.db_path) as conn:
        await conn.execute("UPDATE series SET next_sync_after = NULL")
        await conn.commit()
    await sync_catalog(settings=cfg, transport=router(fake), provider_kwargs=NO_LIMIT, today=TODAY)
    changed = await rows(cfg.db_path, "SELECT * FROM notifications_log WHERE event_type = 'date_changed'")
    assert changed == []
    history = await rows(cfg.db_path, """SELECT h.* FROM release_date_history h JOIN books b ON b.id = h.book_id
                                         WHERE b.asin = 'A2' AND h.old_date IS NOT NULL""")
    assert len(history) == 1 and history[0]["new_date"] == "2020-01-03"


async def test_matcher_indexes_exist(tmp_path: Path) -> None:
    cfg = settings(tmp_path)
    await init_db(cfg.db_path)
    names = {r["name"] for r in await rows(cfg.db_path, "SELECT name FROM sqlite_master WHERE type = 'index'")}
    assert {"idx_books_isbn", "idx_books_hardcover_id", "idx_books_alt_asins"} <= names
    plan = await rows(cfg.db_path, "EXPLAIN QUERY PLAN SELECT * FROM books WHERE isbn = 'x'")
    assert any("idx_books_isbn" in r["detail"] for r in plan)


async def test_late_acquisition_without_asin_folds_duplicate(tmp_path: Path) -> None:
    cfg = settings(tmp_path)
    ids = await seed(cfg.db_path, "Matt Dinniman", "Dungeon Crawler Carl", [
        {"title": "Dungeon Crawler Carl", "sequence": "1", "asin": "A1"}])
    fake = dcc_catalogue()
    await sync_catalog(settings=cfg, transport=router(fake), provider_kwargs=NO_LIMIT, today=TODAY, with_deals=False)
    # The family buys book 2; the ABS sync adds it without an ASIN and with a messier title.
    async with open_db(cfg.db_path) as conn:
        await conn.execute(
            """INSERT INTO books (id, series_id, author_id, title, normalized_title, sequence, sequence_num,
                   source_provider, ownership_status, abs_item_id)
               VALUES ('abs2', ?, ?, 'Carls Doomsday Scenario (Unabridged)', 'carls doomsday scenario unabridged',
                   '2', 2.0, 'abs', 'owned', 'item-2')""", (ids["series"], ids["author"]))
        await conn.execute("UPDATE series SET next_sync_after = NULL")
        await conn.commit()
    result = await sync_catalog(settings=cfg, transport=router(fake), provider_kwargs=NO_LIMIT, today=TODAY,
                                with_deals=False)
    assert result.counts["duplicates_folded"] == 1
    book2 = await rows(cfg.db_path, "SELECT * FROM books WHERE asin = 'A2'")
    assert len(book2) == 1 and book2[0]["id"] == "abs2" and book2[0]["ownership_status"] == "owned"
    assert book2[0]["release_date"] == "2020-01-01"
    assert (await rows(cfg.db_path, "SELECT count(*) AS n FROM release_date_history WHERE book_id = 'abs2'"))[0]["n"] == 1


async def test_omnibus_range_marks_volumes_owned(tmp_path: Path) -> None:
    cfg = settings(tmp_path)
    await seed(cfg.db_path, "Matt Dinniman", "Dungeon Crawler Carl", [
        {"title": "Dungeon Crawler Carl Books 1-3", "sequence": "1-3"}], audible_series_asin="SER")
    fake = dcc_catalogue()
    await sync_catalog(settings=cfg, transport=router(fake), provider_kwargs=NO_LIMIT, today=TODAY, with_deals=False)
    status = {r["asin"]: r["ownership_status"] for r in await rows(cfg.db_path, "SELECT * FROM books WHERE asin IS NOT NULL")}
    assert status["A1"] == status["A2"] == status["A25"] == status["A3"] == "owned_via_omnibus"
    assert status["A4"] == "missing"
    confidence = {r["asin"]: r["match_confidence"] for r in await rows(cfg.db_path, "SELECT * FROM books WHERE asin IS NOT NULL")}
    assert confidence["A1"] == "range"  # matched by range, not fuzzy-merged into the omnibus row


async def test_edition_preference_and_separate_ownership(tmp_path: Path) -> None:
    cfg = settings(tmp_path)
    await seed(cfg.db_path, "Brandon Sanderson", "The Stormlight Archive", [
        {"title": "The Way of Kings", "sequence": "1", "asin": "W1", "publisher": "Macmillan Audio"}])
    fake = FakeAudible()
    fake.add(product("W1", "The Way of Kings", "1", series_asin="STORM", series_title="The Stormlight Archive",
                     author="Brandon Sanderson", publisher="Macmillan Audio"))
    fake.add(product("G1", "The Way of Kings (1 of 5) [Dramatized Adaptation]", "1", series_asin="STORM",
                     series_title="The Stormlight Archive", author="Brandon Sanderson", publisher="GraphicAudio"))
    fake.add(product("W2", "Words of Radiance", "2", series_asin="STORM", series_title="The Stormlight Archive",
                     author="Brandon Sanderson", publisher="Macmillan Audio"))
    fake.series["STORM"] = ("The Stormlight Archive", ["W1", "G1", "W2"])
    await sync_catalog(settings=cfg, transport=router(fake), provider_kwargs=NO_LIMIT, today=TODAY, with_deals=False)

    books = {r["asin"]: r for r in await rows(cfg.db_path, "SELECT * FROM books")}
    assert books["G1"]["edition_type"] == "dramatized" and books["G1"]["ownership_status"] == "missing"
    assert {r["asin"] for r in await rows(cfg.db_path, "SELECT asin FROM v_missing_books")} == {"W2"}
    from backend.edition_coverage import refresh_edition_coverage

    async def prefer(edition: str) -> set[str]:
        async with open_db(cfg.db_path) as conn:
            await conn.execute("UPDATE series SET edition_preference = ?", (edition,))
            await refresh_edition_coverage(conn)
            await conn.commit()
        return {r["asin"] for r in await rows(cfg.db_path, "SELECT asin FROM v_missing_books")}

    # Owning the standard edition counts as owning the book (December 19, 2026) ...
    assert await prefer("dramatized") == set()
    # ... unless the series wants both editions.
    assert await prefer("both") == {"G1", "W2"}


async def test_fuzzy_review_band_and_author_title_search_discovery(tmp_path: Path) -> None:
    cfg = settings(tmp_path)
    await seed(cfg.db_path, "Matt Dinniman", "Dungeon Crawler Carl", [
        {"title": "Dungeon Crawler Carl", "sequence": "1"},           # no ASIN: series found by search
        {"title": "Carls Doomsday Scenarios Extended", "sequence": "2"},  # 0.80-0.87 -> review
    ])
    fake = dcc_catalogue()
    fake.search_results = lambda params: [fake.products["A1"]] if params.get("title") == "Dungeon Crawler Carl" else []
    await sync_catalog(settings=cfg, transport=router(fake), provider_kwargs=NO_LIMIT, today=TODAY, with_deals=False)
    assert fake.searches and fake.searches[0]["author"] == "Matt Dinniman"
    ratio = title_ratio("Carl's Doomsday Scenario", "Carls Doomsday Scenarios Extended")
    assert 0.80 <= ratio < 0.88
    review = await rows(cfg.db_path, "SELECT * FROM books WHERE asin = 'A2'")
    assert review[0]["match_confidence"] == "needs_review"
    assert "A2" not in {r["asin"] for r in await rows(cfg.db_path, "SELECT asin FROM v_missing_books")}


async def test_narrator_change_flagged(tmp_path: Path) -> None:
    cfg = settings(tmp_path)
    await seed(cfg.db_path, "Matt Dinniman", "Dungeon Crawler Carl", [
        {"title": "Dungeon Crawler Carl", "sequence": "1", "asin": "A1"}])
    fake = dcc_catalogue()
    fake.products["A3"]["narrators"] = [{"name": "Someone Else"}]
    await sync_catalog(settings=cfg, transport=router(fake), provider_kwargs=NO_LIMIT, today=TODAY, with_deals=False)
    flagged = await rows(cfg.db_path, "SELECT asin FROM books WHERE narrator_mismatch = 1")
    # A3 breaks from the owned book 1's narrator; A4 returns to him, so it is not flagged.
    assert [r["asin"] for r in flagged] == ["A3"]
    events = await rows(cfg.db_path, "SELECT * FROM notifications_log WHERE event_type = 'narrator_change'")
    assert len(events) == 1 and events[0]["dedupe_key"].startswith("narrchg:")


async def test_hardcover_fallback_skips_released_print_only(tmp_path: Path) -> None:
    cfg = settings(tmp_path, HARDCOVER_API_KEY="hc")
    await seed(cfg.db_path, "Will Wight", "Cradle", [{"title": "Unsouled", "sequence": "1"}])
    fake = FakeAudible()  # Audible knows nothing about this series

    def hardcover(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        if "SeriesByName" in body["query"]:
            return _json({"data": {"search": {"ids": ["7"], "results": {"hits": [
                {"document": {"id": "7", "name": "Cradle", "author_name": "Will Wight"}}]}}}})
        audio = [{"id": 1, "asin": None, "isbn_13": None, "release_date": "2016-09-01", "publisher": None,
                  "language": {"code2": "en"}, "edition_format": "Audible Audio"}]
        return _json({"data": {"series": [{"id": 7, "name": "Cradle", "author": {"name": "Will Wight"}, "book_series": [
            {"position": 1, "book": {"id": 70, "title": "Unsouled", "contributions": [], "editions": audio}},
            {"position": 2, "book": {"id": 71, "title": "Soulsmith", "contributions": [], "editions": audio}},
            {"position": 3, "book": {"id": 72, "title": "Print Only", "release_date": "2017-01-01",
                                     "contributions": [], "editions": []}},
            {"position": 13, "book": {"id": 73, "title": "Announced", "release_date": "2027-06-01",
                                      "contributions": [], "editions": []}},
        ]}]}})

    await sync_catalog(settings=cfg, transport=router(fake, hardcover), provider_kwargs=NO_LIMIT, today=TODAY,
                       with_deals=False)
    titles = {r["title"]: r for r in await rows(cfg.db_path, "SELECT * FROM books")}
    assert "Print Only" not in titles
    assert titles["Announced"]["release_status"] == "upcoming"
    assert titles["Unsouled"]["hardcover_book_id"] == 70  # owned row merged by title
    assert (await rows(cfg.db_path, "SELECT hardcover_series_id FROM series"))[0]["hardcover_series_id"] == 7


async def test_provider_failure_backs_series_off(tmp_path: Path) -> None:
    cfg = settings(tmp_path)
    await seed(cfg.db_path, "Matt Dinniman", "Dungeon Crawler Carl", [
        {"title": "Dungeon Crawler Carl", "sequence": "1", "asin": "A1"}])
    fake = dcc_catalogue()
    fake.fail = True
    result = await sync_catalog(settings=cfg, transport=router(fake), provider_kwargs={**NO_LIMIT, "max_retries": 0},
                                today=TODAY, with_deals=False)
    assert result.series_failed == 1 and result.status == "failed"
    series = (await rows(cfg.db_path, "SELECT * FROM series"))[0]
    assert series["consecutive_failures"] == 1 and series["next_sync_after"] is not None
    run = (await rows(cfg.db_path, "SELECT * FROM sync_runs WHERE job_type = 'catalog_sync'"))[0]
    assert run["status"] == "failed" and "500" in run["error_summary"]


async def test_deals_captured_for_missing_only(tmp_path: Path) -> None:
    cfg = settings(tmp_path)
    await seed(cfg.db_path, "Matt Dinniman", "Dungeon Crawler Carl", [
        {"title": "Dungeon Crawler Carl", "sequence": "1", "asin": "A1"}])
    fake = dcc_catalogue()
    for asin in ("A1", "A2"):
        fake.products[asin]["price"] = {"list_price": {"base": 20.0, "currency_code": "USD"},
                                        "lowest_price": {"base": 12.0, "currency_code": "USD", "type": "sale"}}
        fake.products[asin]["plans"] = [{"plan_name": "US Minerva"}]
    await sync_catalog(settings=cfg, transport=router(fake), provider_kwargs=NO_LIMIT, today=TODAY)
    assert (await rows(cfg.db_path, "SELECT price_list FROM books WHERE asin = 'A2'"))[0]["price_list"] is None  # off by default
    async with open_db(cfg.db_path) as conn:
        await conn.execute("UPDATE series SET next_sync_after = NULL")
        await conn.commit()
    await sync_catalog(settings=cfg, transport=router(fake), provider_kwargs=NO_LIMIT, today=TODAY, with_deals=True)
    books = {r["asin"]: r for r in await rows(cfg.db_path, "SELECT * FROM books")}
    assert books["A2"]["price_sale"] == 12.0 and books["A2"]["audible_plus"] == 1
    assert books["A1"]["price_list"] is None  # owned: never priced


async def test_future_only_series(tmp_path: Path) -> None:
    cfg = settings(tmp_path)
    await seed(cfg.db_path, "Matt Dinniman", "Dungeon Crawler Carl", [
        {"title": "Dungeon Crawler Carl", "sequence": "1", "asin": "A1"}], tracking_mode="future_only")
    await sync_catalog(settings=cfg, transport=router(dcc_catalogue()), provider_kwargs=NO_LIMIT, today=TODAY,
                       with_deals=False)
    assert {r["asin"] for r in await rows(cfg.db_path, "SELECT asin FROM v_missing_books")} == {"A4", "A5"}


# -- narrator scan & discovery ------------------------------------------------------------------


async def test_narrator_scan_links_tracked_series_and_parks_the_rest(tmp_path: Path) -> None:
    cfg = settings(tmp_path)
    await seed(cfg.db_path, "Matt Dinniman", "Dungeon Crawler Carl", [
        {"title": "Dungeon Crawler Carl", "sequence": "1", "asin": "A1"}], audible_series_asin="SER")
    async with open_db(cfg.db_path) as conn:
        await conn.execute("INSERT INTO narrators (id, name, normalized_name, followed) VALUES ('n1', 'Jeff Hays', 'jeff hays', 1)")
        await conn.commit()
    fake = dcc_catalogue()
    other = product("Z1", "Some Other Book", None, author="Other Author", release="2027-02-01")
    fake.search_results = lambda params: [fake.products["A4"], other] if params.get("narrator") else []

    result = await scan_followed_narrators(settings=cfg, transport=router(fake), provider_kwargs=NO_LIMIT, today=TODAY)
    assert result.linked_to_series == 1 and result.stored_standalone == 1 and result.events_queued == 0
    books = {r["asin"]: r for r in await rows(cfg.db_path, "SELECT * FROM books")}
    assert books["A4"]["series_id"] is not None
    assert books["Z1"]["series_id"] is None
    assert "Z1" not in {r["asin"] for r in await rows(cfg.db_path, "SELECT asin FROM v_missing_books")}
    notes = await rows(cfg.db_path, "SELECT * FROM notifications_log WHERE event_type = 'narrator_new_release'")
    assert {n["delivery_status"] for n in notes} == {"suppressed"}  # first scan

    newer = product("Z2", "Brand New", None, author="Other Author", release="2027-08-01")
    fake.search_results = lambda params: [newer, other]
    async with open_db(cfg.db_path) as conn:
        await conn.execute("UPDATE narrators SET last_scanned_at = '2027-04-01 00:00:00'")
        await conn.commit()
    result = await scan_followed_narrators(settings=cfg, transport=router(fake), provider_kwargs=NO_LIMIT, today=TODAY)
    assert result.books_seen == 1 and result.events_queued == 1  # Z1 is older than the watermark


async def test_new_series_discovery(tmp_path: Path) -> None:
    cfg = settings(tmp_path)
    await init_db(cfg.db_path)
    async with open_db(cfg.db_path) as conn:
        await add_watch_author(conn, "Matt Dinniman")
        await add_watch_series(conn, "Dungeon Crawler Carl", "Matt Dinniman", "SER")
        await conn.commit()
    fake = dcc_catalogue()
    fake.search_results = lambda params: [
        fake.products["A1"],  # known series
        product("K1", "Kaiju Battlefield Surgeon", "1", series_asin="KAIJU", series_title="Kaiju", release="2026-12-01"),
        product("O1", "Old Series Start", "1", series_asin="OLD", series_title="Old Series", release="2015-01-01"),
        product("K2", "Kaiju 2", "2", series_asin="KAIJU", series_title="Kaiju", release="2027-06-01"),
    ]
    result = await discover_new_series(settings=cfg, transport=router(fake), provider_kwargs=NO_LIMIT, today=TODAY)
    assert result.series_created == 2 and result.alerts == 1
    launches = {n["delivery_status"] for n in await rows(
        cfg.db_path, "SELECT * FROM notifications_log WHERE event_type = 'new_series_launch'")}
    assert launches == {"queued", "suppressed"}
    series = {r["title"]: r for r in await rows(cfg.db_path, "SELECT * FROM series")}
    assert series["Kaiju"]["audible_series_asin"] == "KAIJU"
    assert fake.searches[0]["products_sort_by"] == "-ReleaseDate"


async def test_watchlist_relinks_on_abs_name(tmp_path: Path) -> None:
    cfg = settings(tmp_path)
    await init_db(cfg.db_path)
    async with open_db(cfg.db_path) as conn:
        first = await add_watch_series(conn, "Cradle", "Will Wight")
        again = await add_watch_series(conn, "cradle", "will wight", audible_series_asin="CR")
        await conn.commit()
    assert first == again
    series = await rows(cfg.db_path, "SELECT * FROM series")
    assert len(series) == 1 and series[0]["audible_series_asin"] == "CR"


def test_cover_allowlist() -> None:
    assert cover_host_allowed("https://m.media-amazon.com/images/I/x.jpg")
    assert cover_host_allowed("https://is1-ssl.mzstatic.com/image/x.jpg")
    assert not cover_host_allowed("http://m.media-amazon.com/x.jpg")  # https only
    assert not cover_host_allowed("https://evil.example.com/x.jpg")
    assert not cover_host_allowed("https://media-amazon.com.evil.example/x.jpg")


# -- books in more than one series (laptop test, December 19) ----------------------------------


def riftwar_catalogue() -> FakeAudible:
    """Audible's umbrella 'Riftwar Cycle' listing, with ASINs that differ from the owned copies."""
    fake = FakeAudible()
    kw = dict(series_asin="RIFT", series_title="Riftwar Cycle", author="Raymond E. Feist", publisher="Harper",
              narrators=("Peter Joyce",))
    fake.add(product("R1", "Magician: Apprentice", "1", **kw))
    fake.add(product("R2", "Magician: Master", "2", **kw))
    fake.add(product("R5", "Daughter of the Empire", "5", **kw))
    fake.add(product("R6", "Servant of the Empire", "6", **kw))
    fake.add(product("R7", "Mistress of the Empire", "7", **kw))
    fake.add(product("R20", "Flight of the Nighthawks", "20", **kw))
    fake.add(product("R21", "The Riftwar Roleplaying Game", "21", **kw))
    fake.add(product("RX", "Tales of Midkemia", None, **kw))
    fake.products["RX"]["relationships"] = [{"asin": "RIFT", "relationship_to_product": "parent",
                                             "relationship_type": "series", "title": "Riftwar Cycle"}]
    fake.series["RIFT"] = ("Riftwar Cycle", ["R1", "R2", "R5", "R6", "R7", "R20", "R21", "RX"])
    return fake


async def _riftwar_db(cfg: Settings) -> dict[str, str]:
    """Owned copies filed under ABS sibling series; 'Riftwar Cycle' itself is tracked by Audible id."""
    ids = await seed(cfg.db_path, "Raymond E. Feist", "The Empire Trilogy", [
        {"title": "Daughter of the Empire", "sequence": "1", "asin": "OWN5"},
        {"title": "Servant of the Empire", "sequence": "2", "asin": "OWN6"},
        {"title": "Magician: Master", "sequence": "2", "in_series": False},
        {"title": "Flight of the Night Hawks", "sequence": "1", "in_series": False},
    ])
    ids["rift"] = str(uuid.uuid4())
    async with open_db(cfg.db_path) as conn:
        await conn.execute(
            "INSERT INTO series (id, title, normalized_title, author_id, audible_series_asin, last_synced_at) "
            "VALUES (?, 'Riftwar Cycle', 'riftwar cycle', ?, 'RIFT', '2026-12-01 00:00:00')",
            (ids["rift"], ids["author"]))
        await conn.execute("UPDATE series SET tracking_mode = 'ignored' WHERE id = ?", (ids["series"],))
        await conn.commit()
    return ids


async def test_owned_book_in_sibling_series_is_not_missing(tmp_path: Path) -> None:
    cfg = settings(tmp_path)
    ids = await _riftwar_db(cfg)
    await sync_catalog(settings=cfg, transport=router(riftwar_catalogue()), provider_kwargs=NO_LIMIT, today=TODAY,
                       series_ids=[ids["rift"]], fetch_covers=False)
    missing = {r["title"] for r in await rows(cfg.db_path, "SELECT title FROM v_missing_books")}
    # Owned under "The Empire Trilogy" or with no series: not missing, whatever the ASIN.
    assert "Daughter of the Empire" not in missing and "Servant of the Empire" not in missing
    assert "Flight of the Nighthawks" not in missing  # spacing difference only
    assert "Magician: Master" not in missing
    # Genuinely missing: a different subtitle is a different book.
    assert {"Magician: Apprentice", "Mistress of the Empire"} <= missing
    # Tie-in products and unnumbered companions in a numbered series are skipped.
    assert "The Riftwar Roleplaying Game" not in missing and "Tales of Midkemia" not in missing
    # The owned row keeps its primary series and gains the umbrella membership at its position.
    member = await rows(cfg.db_path, "SELECT bs.*, b.series_id AS primary_series FROM book_series bs "
                                     "JOIN books b ON b.id = bs.book_id WHERE b.title = 'Daughter of the Empire'")
    by_series = {m["series_id"]: m for m in member}
    assert member[0]["primary_series"] == ids["series"]
    assert by_series[ids["rift"]]["sequence_num"] == 5.0 and by_series[ids["rift"]]["is_primary"] == 0
    assert by_series[ids["series"]]["is_primary"] == 1
    # The series-less owned book is placed in the series it was matched into.
    master = await rows(cfg.db_path, "SELECT series_id, alt_asins_json, asin FROM books WHERE title = 'Magician: Master'")
    assert master[0]["series_id"] == ids["rift"] and master[0]["asin"] == "R2"


async def test_earlier_cross_series_duplicate_is_folded(tmp_path: Path) -> None:
    cfg = settings(tmp_path)
    ids = await _riftwar_db(cfg)
    # A previous (pre-fix) run left an upstream 'missing' copy of an owned book in Riftwar Cycle.
    async with open_db(cfg.db_path) as conn:
        await conn.execute(
            """INSERT INTO books (id, series_id, author_id, title, normalized_title, sequence, sequence_num, asin,
                   source_provider, ownership_status, release_date)
               VALUES ('dup', ?, ?, 'Daughter of the Empire', 'daughter of the empire', '5', 5.0, 'R5', 'audible',
                   'missing', '1987-06-01')""", (ids["rift"], ids["author"]))
        await conn.commit()
    result = await sync_catalog(settings=cfg, transport=router(riftwar_catalogue()), provider_kwargs=NO_LIMIT,
                                today=TODAY, series_ids=[ids["rift"]], fetch_covers=False)
    assert result.counts["duplicates_folded"] >= 1
    daughter = await rows(cfg.db_path, "SELECT * FROM books WHERE title = 'Daughter of the Empire'")
    assert len(daughter) == 1 and daughter[0]["ownership_status"] == "owned"
    assert json.loads(daughter[0]["alt_asins_json"]) == ["R5"]
    assert (await rows(cfg.db_path, "SELECT count(*) AS n FROM book_series WHERE book_id = ?",
                       (daughter[0]["id"],)))[0]["n"] == 2


async def test_book_series_triggers_follow_primary(tmp_path: Path) -> None:
    cfg = settings(tmp_path)
    ids = await seed(cfg.db_path, "A", "S1", [{"title": "Book", "sequence": "1"}])
    async with open_db(cfg.db_path) as conn:
        await conn.execute("INSERT INTO series (id, title, normalized_title, author_id) VALUES ('s2', 'S2', 's2', ?)",
                           (ids["author"],))
        await conn.execute("UPDATE books SET series_id = 's2', sequence = '3', sequence_num = 3.0 WHERE id = ?",
                           (ids["Book"],))
        await conn.commit()
    members = await rows(cfg.db_path, "SELECT series_id, sequence_num, is_primary FROM book_series ORDER BY is_primary")
    # Migration 009: the old main series stays as a secondary link, at its old position.
    assert members == [{"series_id": ids["series"], "sequence_num": 1.0, "is_primary": 0},
                       {"series_id": "s2", "sequence_num": 3.0, "is_primary": 1}]


def test_title_helpers_for_real_library_misses() -> None:
    from backend.matcher import loose_title_ratio, strict_title_ratio, strip_series_prefix

    assert strip_series_prefix("Completionist Chronicles Series # 1, Ritualist") == "Ritualist"
    assert clean_title("Mother of Learning Arc 1") == clean_title("Mother of Learning")
    assert loose_title_ratio("The Final Empire", "Mistborn", "Mistborn, Book 1") >= 0.88
    assert strict_title_ratio("Magician: Apprentice", "Magician: Master") < 0.9
    assert strict_title_ratio("A Crown Imperiled", "A Crown Imperilled") >= 0.9
    assert strict_title_ratio("The Churn: An Expanse Novella", "The Churn") >= 0.9
    assert strict_title_ratio("Mistress of the Empire", "Servant of the Empire") < 0.9


async def test_tba_placeholder_never_unreleases_a_book(tmp_path: Path) -> None:
    from backend.matcher import MatchContext, capture_release_date
    from backend.providers.audible import parse_product

    assert parse_product({"asin": "X", "title": "T", "release_date": "2200-01-01",
                          "issue_date": "2020-02-11"}).release_date == "2020-02-11"
    assert parse_product({"asin": "X", "title": "T", "release_date": "2200-01-01"}).release_date == "2200-01-01"
    cfg = settings(tmp_path)
    ids = await seed(cfg.db_path, "A", "S", [{"title": "Owned", "sequence": "1"}])
    async with open_db(cfg.db_path) as conn:
        await conn.execute("""INSERT INTO books (id, series_id, author_id, title, normalized_title, source_provider,
                              ownership_status, release_date) VALUES ('m', ?, ?, 'Old', 'old', 'audible', 'missing',
                              '2020-02-11')""", (ids["series"], ids["author"]))
        ctx = MatchContext(today=TODAY)
        cursor = await conn.execute("SELECT * FROM books WHERE id IN ('m', ?) ORDER BY id", (ids["Owned"],))
        books = {r["id"]: r for r in await cursor.fetchall()}
        assert not await capture_release_date(conn, books["m"], "2200-01-01", "audible", ctx, None)
        assert not await capture_release_date(conn, books[ids["Owned"]], "2200-01-01", "audible", ctx, None)
        await conn.commit()
    got = {r["id"]: r for r in await rows(cfg.db_path, "SELECT id, release_status, release_date FROM books")}
    assert got["m"]["release_status"] == "released" and got[ids["Owned"]]["release_status"] == "released"
    assert got[ids["Owned"]]["release_date"] is None  # "Sabotage": owned books never take a placeholder


async def test_different_title_at_an_owned_number_goes_to_review(tmp_path: Path) -> None:
    """A different title at a number the family owns (a retitled re-release, or an omnibus numbered
    like a volume) goes to Needs review; a contents-list subtitle never matches a volume."""
    cfg = settings(tmp_path)
    ids = await seed(cfg.db_path, "Stephen R. Donaldson", "Thomas Covenant", [
        {"title": "Lord Foul's Bane", "sequence": "1", "asin": "C1"},
        {"title": "The Illearth War", "sequence": "2", "asin": "C2"},
        {"title": "The Wandering Volume 3"},  # unnumbered, number only in the title
    ], audible_series_asin="TC")
    fake = FakeAudible()
    kw = dict(series_asin="TC", series_title="Thomas Covenant", author="Stephen R. Donaldson", publisher="Recorded")
    fake.add(product("C1", "Lord Foul's Bane", "1", **kw))
    fake.add(product("C2", "The Illearth War", "2", **kw))
    fake.add(product("OMNI", "The Chronicles of Thomas Covenant the Unbeliever", "2",
                     subtitle="Lord Foul's Bane, The Illearth War, The Power That Preserves", **kw))
    fake.add(product("C3", "The Power That Preserves", "3", **kw))
    fake.series["TC"] = ("Thomas Covenant", ["C1", "C2", "OMNI", "C3"])
    await sync_catalog(settings=cfg, transport=router(fake), provider_kwargs=NO_LIMIT, today=TODAY,
                       fetch_covers=False)
    illearth = (await rows(cfg.db_path, "SELECT * FROM books WHERE id = ?", (ids["The Illearth War"],)))[0]
    assert illearth["alt_asins_json"] is None and illearth["match_confidence"] == "exact"
    omni = (await rows(cfg.db_path, "SELECT * FROM books WHERE asin = 'OMNI'"))[0]
    assert omni["match_confidence"] == "needs_review"
    missing = {r["title"] for r in await rows(cfg.db_path, "SELECT title FROM v_missing_books")}
    # "The Wandering Volume 3" (owned, unnumbered) is Audible's #3.
    assert missing == set()
    assert (await rows(cfg.db_path, "SELECT asin FROM books WHERE id = ?",
                       (ids["The Wandering Volume 3"],)))[0]["asin"] == "C3"


def test_series_ref_choice_prefers_publication_order() -> None:
    from backend.catalog_sync import _pick_series_ref
    from backend.providers.models import SeriesRef

    refs = [SeriesRef(name="Riftwar Cycle [Chronological Order]", provider_series_id="B01"),
            SeriesRef(name="Riftwar Cycle [Publication Order]", provider_series_id="B0D"),
            SeriesRef(name="The Empire Trilogy", provider_series_id="B05")]
    assert _pick_series_ref(refs, "Riftwar Cycle") == "B0D"
    assert _pick_series_ref(list(reversed(refs)), "Riftwar Cycle") == "B0D"
    assert _pick_series_ref(refs, "The Empire Trilogy") == "B05"


# -- full review fixes ----------------------------------------------------------------------------


async def test_abs_sync_records_every_series_of_an_item(tmp_path: Path) -> None:
    from backend.sync_abs import sync_abs_library

    item = {"id": "li_daughter", "relPath": "Feist/Daughter", "addedAt": 1700000000000,
            "media": {"metadata": {"title": "Daughter of the Empire", "authorName": "Raymond E. Feist", "asin": "OWN5"}}}

    def member(series_id: str, name: str, seq: str) -> dict[str, Any]:
        return {"id": series_id, "name": name, "books": [{"id": "li_daughter", "media": {"metadata": {
            "title": "Daughter of the Empire", "authors": [{"id": "aut_feist", "name": "Raymond E. Feist"}],
            "series": [{"id": "ser_empire", "name": "The Empire Trilogy", "sequence": "1"},
                       {"id": "ser_pub", "name": "Riftwar Cycle [Publication Order]", "sequence": "5"}]}}}]}

    series_payload = [member("ser_empire", "The Empire Trilogy", "1"),
                      member("ser_pub", "Riftwar Cycle [Publication Order]", "5")]

    def handler(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if path.endswith("/items"):
            return _json({"results": [item], "total": 1, "limit": 500, "page": 0})
        if path.endswith("/series"):
            return _json({"results": series_payload, "total": 2, "limit": 500, "page": 0})
        if path.endswith("/api/me"):
            return _json({"id": "usr", "username": "Ross", "mediaProgress": []})
        if path.endswith("/api/me/items-in-progress"):
            return _json({"libraryItems": []})
        return _json({}, 404)

    from cryptography.fernet import Fernet

    db = tmp_path / "abs.db"
    cfg = Settings(_env_file=None, ABS_URL="https://abs.local", ABS_API_TOKEN="tok", ABS_LIBRARY_ID="lib",
                   SETTINGS_ENCRYPTION_KEY=Fernet.generate_key().decode(), SQLITE_DB_PATH=str(db))
    await sync_abs_library(db_path=db, settings=cfg, transport=httpx.MockTransport(handler))
    members = await rows(db, "SELECT s.title, bs.sequence_num, bs.is_primary, bs.source FROM book_series bs "
                             "JOIN series s ON s.id = bs.series_id ORDER BY bs.is_primary DESC")
    assert [(m["title"], m["sequence_num"], m["is_primary"]) for m in members] == [
        ("The Empire Trilogy", 1.0, 1), ("Riftwar Cycle [Publication Order]", 5.0, 0)]
    # A rerun rebuilds the secondary memberships instead of piling them up.
    await sync_abs_library(db_path=db, settings=cfg, transport=httpx.MockTransport(handler))
    assert len(await rows(db, "SELECT * FROM book_series")) == 2


async def test_repeated_title_in_listing_is_not_a_cross_series_match(tmp_path: Path) -> None:
    """Cultivating Chaos #1 and #2 are both titled "Cultivating Chaos"; #1 is shelved elsewhere.
    Listings are normally processed in order (so #1 links first); this checks #2 on its own."""
    from backend.matcher import MatchContext, SeriesInfo, upsert_upstream_book
    from backend.providers.models import ProviderBook

    cfg = settings(tmp_path)
    ids = await seed(cfg.db_path, "William D. Arand", "Cultivating Chaos Books", [
        {"title": "Cultivating Chaos", "sequence": "1", "asin": "CC1"}])
    async with open_db(cfg.db_path) as conn:
        await conn.execute("INSERT INTO series (id, title, normalized_title, author_id) "
                           "VALUES ('cc', 'Cultivating Chaos', 'cultivating chaos', ?)", (ids["author"],))
        info = SeriesInfo("cc", "Cultivating Chaos", ids["author"], "full_series", "standard", False)
        ctx = MatchContext(today=TODAY, listing_asins={"CC1": 1.0, "CC2": 2.0})
        result = await upsert_upstream_book(
            conn, info, ProviderBook(source_provider="audible", title="Cultivating Chaos", asin="CC2"), "2", ctx)
        await conn.commit()
    assert result.action == "inserted"
    missing = await rows(cfg.db_path, "SELECT asin, sequence FROM v_missing_books")
    assert [(m["asin"], m["sequence"]) for m in missing] == [("CC2", "2")]


async def test_folded_duplicate_alerts_are_never_delivered(tmp_path: Path) -> None:
    cfg = settings(tmp_path)
    ids = await _riftwar_db(cfg)
    async with open_db(cfg.db_path) as conn:
        await conn.execute(
            """INSERT INTO books (id, series_id, author_id, title, normalized_title, sequence, sequence_num, asin,
                   source_provider, ownership_status) VALUES ('dup', ?, ?, 'Daughter of the Empire',
                   'daughter of the empire', '5', 5.0, 'R5', 'audible', 'missing')""", (ids["rift"], ids["author"]))
        await conn.execute(
            """INSERT INTO notifications_log (id, book_id, series_id, event_type, dedupe_key, delivery_status, payload)
               VALUES ('n1', 'dup', ?, 'new_announcement', 'new:dup', 'queued', '{}')""", (ids["rift"],))
        await conn.commit()
    await sync_catalog(settings=cfg, transport=router(riftwar_catalogue()), provider_kwargs=NO_LIMIT, today=TODAY,
                       series_ids=[ids["rift"]], fetch_covers=False)
    note = (await rows(cfg.db_path, "SELECT * FROM notifications_log WHERE id = 'n1'"))[0]
    assert note["delivery_status"] == "suppressed" and note["book_id"] == ids["Daughter of the Empire"]
    # Search finds the book under every series it is in.
    hits = await rows(cfg.db_path, "SELECT entity_id FROM search_fts WHERE search_fts MATCH 'riftwar' "
                                   "AND entity_type = 'book'")
    assert ids["Daughter of the Empire"] in {h["entity_id"] for h in hits}


def test_strict_titles_must_carry_the_same_numbers() -> None:
    from backend.matcher import strict_title_ratio, title_numbers

    assert strict_title_ratio("Cradle Book 4", "Cradle Book 3") == 0.0
    assert strict_title_ratio("Mother of Learning Arc 2", "Mother of Learning Arc 1") == 0.0
    assert strict_title_ratio("Threads of Destiny: Volume 2", "Threads of Destiny: Volume 1") == 0.0
    assert strict_title_ratio("Cultivating Chaos 3", "Cultivating Chaos") == 0.0
    assert strict_title_ratio("Magician's End Part 3", "Magician's End") == 0.0
    assert title_numbers("Completionist Chronicles Series # 1, Ritualist") == frozenset()
    assert strict_title_ratio("Daughter of the Empire", "Daughter of the Empire (Unabridged)") >= 0.9


async def test_cross_series_never_merges_a_different_number(tmp_path: Path) -> None:
    """Owned "Cradle Book 3" shelved elsewhere must not absorb Audible's "Cradle Book 4"."""
    cfg = settings(tmp_path)
    ids = await seed(cfg.db_path, "Will Wight", "Cradle Shelf", [{"title": "Cradle Book 3", "sequence": "1", "asin": "OWN3"}])
    async with open_db(cfg.db_path) as conn:
        await conn.execute("INSERT INTO series (id, title, normalized_title, author_id, audible_series_asin) "
                           "VALUES ('cr', 'Cradle', 'cradle', ?, 'CRS')", (ids["author"],))
        await conn.commit()
    fake = FakeAudible()
    kw = dict(series_asin="CRS", series_title="Cradle", author="Will Wight", publisher="Hidden Gnome")
    fake.add(product("CR4", "Cradle Book 4", "4", **kw))
    fake.series["CRS"] = ("Cradle", ["CR4"])
    await sync_catalog(settings=cfg, transport=router(fake), provider_kwargs=NO_LIMIT, today=TODAY,
                       series_ids=["cr"], fetch_covers=False)
    owned = (await rows(cfg.db_path, "SELECT * FROM books WHERE id = ?", (ids["Cradle Book 3"],)))[0]
    assert owned["asin"] == "OWN3" and owned["alt_asins_json"] is None
    assert [r["asin"] for r in await rows(cfg.db_path, "SELECT asin FROM v_missing_books")] == ["CR4"]


async def test_unnumbered_announcement_is_kept(tmp_path: Path) -> None:
    cfg = settings(tmp_path)
    await seed(cfg.db_path, "Matt Dinniman", "Dungeon Crawler Carl", [
        {"title": "Dungeon Crawler Carl", "sequence": "1", "asin": "A1"}])
    fake = dcc_catalogue()
    fake.add(product("ANN", "Untitled Next Book", None, release="2027-06-01"))
    fake.add(product("COLL", "The Dungeon Anarchist's Companion", None, release="2022-01-01"))
    for asin in ("ANN", "COLL"):
        fake.products[asin]["relationships"] = [{"asin": "SER", "relationship_to_product": "parent",
                                                 "relationship_type": "series", "title": "Dungeon Crawler Carl"}]
    fake.series["SER"][1].extend(["ANN", "COLL"])
    await sync_catalog(settings=cfg, transport=router(fake), provider_kwargs=NO_LIMIT, today=TODAY, fetch_covers=False)
    titles = {r["title"] for r in await rows(cfg.db_path, "SELECT title FROM books")}
    assert "Untitled Next Book" in titles and "The Dungeon Anarchist's Companion" not in titles


async def test_two_editions_at_one_number_are_one_book(tmp_path: Path) -> None:
    """Riftwar [Publication Order] lists two editions of "Daughter of the Empire" at #5 (the
    family owns the later one); Mistborn lists "Mistborn" and "The Final Empire" at #1."""
    cfg = settings(tmp_path)
    ids = await _riftwar_db(cfg)
    fake = riftwar_catalogue()
    kw = dict(series_asin="RIFT", series_title="Riftwar Cycle", author="Raymond E. Feist", publisher="Harper")
    fake.add(product("R5OLD", "Daughter of the Empire", "5", **kw))
    fake.add(product("R5OWN", "Daughter of the Empire", "5", **kw))
    async with open_db(cfg.db_path) as conn:
        await conn.execute("UPDATE books SET asin = 'R5OWN' WHERE id = ?", (ids["Daughter of the Empire"],))
        await conn.commit()
    fake.series["RIFT"] = ("Riftwar Cycle", ["R5OLD", "R5OWN", "R1", "R2"])  # older edition listed first
    await sync_catalog(settings=cfg, transport=router(fake), provider_kwargs=NO_LIMIT, today=TODAY,
                       series_ids=[ids["rift"]], fetch_covers=False)
    missing = {r["title"] for r in await rows(cfg.db_path, "SELECT title FROM v_missing_books")}
    assert "Daughter of the Empire" not in missing

    cfg2 = settings(tmp_path / "m")
    await seed(cfg2.db_path, "Brandon Sanderson", "Mistborn", [{"title": "Mistborn Trilogy", "sequence": "1-3"}],
               audible_series_asin="MB")
    mb = FakeAudible()
    kw = dict(series_asin="MB", series_title="Mistborn", author="Brandon Sanderson", publisher="Macmillan")
    mb.add(product("FE", "The Final Empire", "1", subtitle="Mistborn Book 1", **kw))
    mb.add(product("MB1", "Mistborn", "1", subtitle="Mistborn, Book 1", **kw))
    mb.add(product("WA", "The Well of Ascension", "2", subtitle="Mistborn, Book 2", **kw))
    mb.series["MB"] = ("Mistborn", ["FE", "MB1", "WA"])
    await sync_catalog(settings=cfg2, transport=router(mb), provider_kwargs=NO_LIMIT, today=TODAY, fetch_covers=False)
    ones = await rows(cfg2.db_path, "SELECT * FROM books WHERE sequence_num = 1 AND is_omnibus = 0")
    assert len(ones) == 1 and json.loads(ones[0]["alt_asins_json"] or "[]") + [ones[0]["asin"]] in (["MB1", "FE"], ["FE", "MB1"])


async def test_book_length_stored_from_audible(tmp_path: Path) -> None:
    """Audible's runtime_length_min lands on the book (new rows, and a row that had none), so the
    Usenet check can flag a release far too small for it (December 27, 2026)."""
    from backend.providers.audible import parse_product

    assert parse_product({"asin": "X", "title": "T", "runtime_length_min": 754}).runtime_minutes == 754
    assert parse_product({"asin": "X", "title": "T", "runtime_length_min": 0}).runtime_minutes is None
    assert parse_product({"asin": "X", "title": "T"}).runtime_minutes is None
    cfg = settings(tmp_path)
    await seed(cfg.db_path, "Matt Dinniman", "Dungeon Crawler Carl", [
        {"title": "Dungeon Crawler Carl", "sequence": "1", "asin": "A1"}])
    fake = dcc_catalogue()
    for asin, minutes in (("A1", 820), ("A2", 900)):
        fake.products[asin]["runtime_length_min"] = minutes
    await sync_catalog(settings=cfg, transport=router(fake), provider_kwargs=NO_LIMIT, today=TODAY)
    books = {r["asin"]: r["runtime_minutes"] for r in await rows(cfg.db_path, "SELECT asin, runtime_minutes FROM books")}
    assert books["A1"] == 820 and books["A2"] == 900
