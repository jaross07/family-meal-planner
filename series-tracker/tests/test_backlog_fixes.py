"""Backlog fixes, December 28, 2026: empty ABS answers, crashed syncs, one bad followed author."""

from __future__ import annotations

import re
from pathlib import Path
from typing import Any

import pytest

from backend import discovery, sync_abs
from backend.db import open_db
from backend.discovery import add_watch_author, discover_new_series
from tests.test_phase1_5 import FakeABS, abs_settings, sync
from tests.test_session3 import NO_LIMIT, TODAY, FakeAudible, product, router, rows, seed, settings

REPO = Path(__file__).resolve().parents[2]


# -- an empty library answer --------------------------------------------------------------------


async def test_empty_answer_fails_and_keeps_the_library(tmp_path: Path) -> None:
    cfg = abs_settings(tmp_path)
    fake = FakeABS()
    fake.add("i1", "Unsouled", ("a1", "Will Wight"), [("s1", "Cradle", "1")], asin="B000000001")
    await sync(cfg, fake)
    full, fake.items = fake.items, []

    with pytest.raises(RuntimeError, match="listed no items, but the library had 1"):
        await sync(cfg, fake)

    assert [r["abs_item_id"] for r in await rows(cfg.db_path, "SELECT * FROM owned_items")] == ["i1"]
    assert (await rows(cfg.db_path, "SELECT * FROM books"))[0]["ownership_status"] == "owned"
    runs = await rows(cfg.db_path, "SELECT status, finished_at FROM sync_runs ORDER BY rowid")
    assert [r["status"] for r in runs] == ["success", "failed"] and runs[1]["finished_at"]
    assert (await rows(cfg.db_path, "SELECT * FROM provider_health WHERE provider_name = 'abs'"))[0]["status"] == "broken"

    fake.items = full
    await sync(cfg, fake)
    assert (await rows(cfg.db_path, "SELECT * FROM provider_health WHERE provider_name = 'abs'"))[0]["status"] == "healthy"


async def test_empty_answer_still_fails_after_an_older_one_cleared_the_item_list(tmp_path: Path) -> None:
    cfg = abs_settings(tmp_path)
    fake = FakeABS()
    fake.add("i1", "Unsouled", ("a1", "Will Wight"), [("s1", "Cradle", "1")])
    await sync(cfg, fake)
    async with open_db(cfg.db_path) as conn:
        await conn.execute("DELETE FROM owned_items")
        await conn.commit()
    fake.items = []
    with pytest.raises(RuntimeError, match="listed no items"):
        await sync(cfg, fake)


async def test_new_empty_library_is_not_a_failure(tmp_path: Path) -> None:
    cfg = abs_settings(tmp_path)
    await sync(cfg, FakeABS())
    assert (await rows(cfg.db_path, "SELECT status FROM sync_runs"))[0]["status"] == "success"


# -- a crash near the end of a sync ---------------------------------------------------------------


async def _crash(*_args: Any, **_kwargs: Any) -> None:
    raise ValueError("boom")


async def test_crashed_sync_is_rolled_back(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    cfg = abs_settings(tmp_path)
    fake = FakeABS()
    fake.add("i1", "Unsouled", ("a1", "Will Wight"), [("s1", "Cradle", "1")])
    fake.add("i2", "Soulsmith", ("a1", "Will Wight"), [("s1", "Cradle", "2")])
    await sync(cfg, fake)
    tables = ("owned_items", "books", "series", "authors", "book_series")
    before = {t: [tuple(r.values()) for r in await rows(cfg.db_path, f"SELECT * FROM {t} ORDER BY 1, 2")] for t in tables}

    fake.items = fake.items[:1]
    fake.add("i3", "The Way of Kings", ("a2", "Brandon Sanderson"), [("s2", "Stormlight", "1")])
    with monkeypatch.context() as m:
        m.setattr(sync_abs, "refresh_edition_coverage", _crash)
        with pytest.raises(ValueError, match="boom"):
            await sync(cfg, fake)

    after = {t: [tuple(r.values()) for r in await rows(cfg.db_path, f"SELECT * FROM {t} ORDER BY 1, 2")] for t in tables}
    assert after == before
    last = (await rows(cfg.db_path, "SELECT * FROM sync_runs ORDER BY rowid DESC"))[0]
    assert (last["status"], last["error_summary"]) == ("failed", "boom")

    await sync(cfg, fake)
    status = {r["title"]: r["ownership_status"] for r in await rows(cfg.db_path, "SELECT * FROM books")}
    assert status == {"Unsouled": "owned", "Soulsmith": "missing", "The Way of Kings": "owned"}


async def test_author_correction_survives_a_crashed_sync(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """A provider's book follows an ABS author only when it changed since the last sync, so a
    crashed sync must not count as the last one."""
    cfg = abs_settings(tmp_path)
    fake = FakeABS()
    fake.add("i1", "Volume One", ("a1", "Pirateaba"), [])
    await sync(cfg, fake)
    async with open_db(cfg.db_path) as conn:
        await conn.execute("UPDATE books SET source_provider = 'audible'")
        await conn.commit()
    fake.add("i1", "Volume One", ("a2", "Corrected Name"), [])
    with monkeypatch.context() as m:
        m.setattr(sync_abs, "refresh_edition_coverage", _crash)
        with pytest.raises(ValueError):
            await sync(cfg, fake)
    await sync(cfg, fake)
    names = await rows(cfg.db_path, "SELECT a.name FROM books b JOIN authors a ON a.id = b.author_id")
    assert [r["name"] for r in names] == ["Corrected Name"]


async def test_profile_deleted_during_a_sync_does_not_fail_it(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    cfg = abs_settings(tmp_path)
    fake = FakeABS()
    fake.add("i1", "Unsouled", ("a1", "Will Wight"), [])
    real = sync_abs._read_profile

    async def read_then_delete(client: Any, conn: Any, profile: Any, *args: Any) -> Any:
        read = await real(client, conn, profile, *args)
        read.progress_by_item["i1"] = (0.5, 0, 1)
        await conn.execute("DELETE FROM abs_profiles")
        await conn.commit()
        return read

    monkeypatch.setattr(sync_abs, "_read_profile", read_then_delete)
    await sync(cfg, fake)
    assert await rows(cfg.db_path, "SELECT * FROM profile_progress") == []


# -- followed authors -----------------------------------------------------------------------------


async def test_one_bad_author_does_not_stop_discovery(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    cfg = settings(tmp_path)
    await seed(cfg.db_path, "Somebody Else", None, [])
    async with open_db(cfg.db_path) as conn:
        for name in ("Good One", "Bad One", "Good Two"):
            await add_watch_author(conn, name)
        await conn.commit()
    fake = FakeAudible()
    for i, name in enumerate(("Good One", "Bad One", "Good Two"), start=1):
        fake.add(product(f"BOOK{i}", f"First of {name}", "1", series_asin=f"SER{i}", series_title=f"Series of {name}",
                         release="2020-01-01", author=name))
    fake.search_results = lambda params: list(fake.products.values())
    real = discovery.upsert_upstream_book

    async def upsert(conn: Any, info: Any, book: Any, *args: Any) -> Any:
        if book.title == "First of Bad One":
            raise ValueError("bad data")  # its series row has been written by now
        return await real(conn, info, book, *args)

    monkeypatch.setattr(discovery, "upsert_upstream_book", upsert)
    result = await discover_new_series(settings=cfg, transport=router(fake), provider_kwargs=NO_LIMIT, today=TODAY)

    series = {r["title"]: r["id"] for r in await rows(cfg.db_path, "SELECT id, title FROM series")}
    assert set(series) == {"Series of Good One", "Series of Good Two"}
    assert (result.authors_checked, result.series_created) == (2, 2)
    assert set(result.new_series_ids) == set(series.values())
    assert result.errors == ["Bad One: bad data"]


# -- settings reach the container -------------------------------------------------------------------


def test_documented_settings_reach_the_container() -> None:
    compose = REPO / "docker-compose.yml"
    if not compose.exists():
        pytest.skip("docker-compose.yml isn't next to the app here")
    text = compose.read_text(encoding="utf-8")
    service = text[text.index("\n  series-tracker:\n"):]
    passed = set(re.findall(r"^      ([A-Z_]+):", service[:service.index("\n    volumes:")], re.M))
    documented = set(re.findall(r"^([A-Z_]+)=", (REPO / "series-tracker/.env.example").read_text(encoding="utf-8"), re.M))
    assert documented - passed == {"PORT"}  # fixed inside the container
