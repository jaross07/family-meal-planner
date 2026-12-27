"""MyAnonamouse search (backend/mam.py). The real site is never called: every answer is a mock."""

from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import httpx
import pytest

from backend import mam
from backend.availability import BookRef
from backend.config import Settings
from backend.db import open_db
from backend.health import run_health_checks
from backend.jobs import resolve_settings
from backend.mam import build_mam_query, daily_target, rolling_search, scan_recent, score_torrent
from backend.providers.mam import SEARCH_URL, parse_size, parse_torrent
from backend.settings_store import validate_setting
from tests.test_login import ABSLogin, make_client, sign_in
from tests.test_session3 import rows
from tests.test_session4 import M2M, make_settings
from tests.test_usenet import wanted_library


def torrent(tor_id: int, title: Any, author: str = "Will Wight", series: tuple[str, str] | None = ("Cradle", "2"),
            **extra: Any) -> dict[str, Any]:
    return {"id": tor_id, "title": title, "main_cat": 13, "author_info": json.dumps({"11": author}),
            "narrator_info": json.dumps({"5": "Travis Baldree"}),
            "series_info": json.dumps({"7": list(series)}) if series else "", "filetype": "m4b", "lang_code": "ENG",
            "size": "412.5 MiB", "added": "2026-12-26 10:00:00", "times_completed": 40, **extra}


class Mam(ABSLogin):
    """Sign-in mock plus MyAnonamouse's search endpoint."""

    def __init__(self) -> None:
        super().__init__()
        self.results: dict[str, list[dict[str, Any]]] = {}
        self.requests: list[dict[str, Any]] = []
        self.cookies: list[str] = []
        self.answer: httpx.Response | None = None
        self.new_cookie: str | None = None

    def __call__(self, request: httpx.Request) -> Any:
        if request.url.host != "www.myanonamouse.net":
            return super().__call__(request)
        assert str(request.url) == SEARCH_URL and request.method == "POST"  # the only allowed endpoint
        tor = json.loads(request.content)["tor"]
        assert tor["main_cat"] == ["13"]  # audiobooks only
        self.requests.append(tor)
        self.cookies.append(request.headers["cookie"])
        if self.answer is not None:
            return self.answer
        found = self.results.get(tor["text"], [])
        headers = {"Set-Cookie": f"mam_id={self.new_cookie}; path=/; secure"} if self.new_cookie else {}
        if not found:
            return httpx.Response(200, json={"error": "Nothing returned, out of 0"}, headers=headers)
        start, size = int(tor["startNumber"]), int(tor["perpage"])
        return httpx.Response(200, json={"data": found[start:start + size], "found": len(found)}, headers=headers)


@pytest.fixture(autouse=True)
def no_spacing(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(mam, "SPACING_SECONDS", 0.0)


def mam_settings(tmp_path: Path, **extra: Any) -> Any:
    return make_settings(tmp_path, **{"MAM_ID": "cookie-1", **extra})


def test_parsing() -> None:
    t = parse_torrent(torrent(9, 1984, "George Orwell", None))
    assert t is not None and t.title == "1984" and t.url == "https://www.myanonamouse.net/t/9"
    assert t.authors == ["George Orwell"] and t.series == [] and t.size_bytes == int(412.5 * 1024**2)
    assert parse_torrent(torrent(9, "Archmage&#039;s Ire")).title == "Archmage's Ire"  # type: ignore[union-attr]
    assert parse_torrent(torrent(9, "An ebook", main_cat=14)) is None
    assert parse_torrent({"title": "no id"}) is None
    assert parse_torrent(torrent(9, "X", author_info="[]", series_info="broken")).authors == []  # type: ignore[union-attr]
    assert parse_size("1.2 GiB") == int(1.2 * 1024**3) and parse_size("1,024") == 1024 and parse_size("big") is None
    assert validate_setting("MAM_ID", " mam_id=abc%2Bd ") == "abc%2Bd"
    assert Settings(_env_file=None, MAM_ID="mam_id=abc; ").MAM_ID == "abc"  # type: ignore[call-arg]
    for bad in ("", "a b", "a; other=1", "a\r\nX: y"):
        with pytest.raises(ValueError):
            validate_setting("MAM_ID", bad)


def test_matching() -> None:
    eng = frozenset({"ENG"})

    def score(book: BookRef, title: str, author: str = "Will Wight", series: tuple[str, str] | None = ("Cradle", "2"),
              **extra: Any) -> float | None:
        t = parse_torrent(torrent(1, title, author, series, **extra))
        assert t is not None
        return score_torrent(book, t, eng)

    soul = BookRef("b", "Soulsmith: Cradle, Book 2", "Will Wight", "Cradle", sequence=2.0)
    assert score(soul, "Soulsmith") and score(soul, "Soulsmith", series=None)
    assert score(soul, "Unsouled", series=("Cradle", "1")) is None
    assert score(soul, "Soulsmith", author="Bob Wight") is None  # same surname, someone else
    assert score(soul, "Soulsmith", lang_code="GER") is None
    assert score(soul, "Soulsmith", tags="GraphicAudio") is None  # dramatized; the standard book is wanted
    assert score(BookRef("d", "Soulsmith", "Will Wight", "Cradle", "dramatized"), "Soulsmith", tags="GraphicAudio")

    # Named after its series: only the position tells the books apart.
    dcc = BookRef("c", "Dungeon Crawler Carl", "Matt Dinniman", "Dungeon Crawler Carl", sequence=1.0)
    name = "Dungeon Crawler Carl"
    assert score(dcc, name, "Matt Dinniman", (name, "1")) and score(dcc, f"{name} 1-3", "Matt Dinniman", (name, "1-3"))
    assert score(dcc, name, "Matt Dinniman", (name, "5")) is None
    assert score(dcc, name, "Matt Dinniman", (name, "1.5")) is None
    assert score(dcc, "Carl's Doomsday Scenario", "Matt Dinniman", (name, "2")) is None

    jn = BookRef("j", "The Last Reaper", "J.N. Chaney, Scott Moon", None)
    assert score(jn, "The Last Reaper", "JN Chaney", None)
    assert build_mam_query(BookRef("a", "Archmage\u2019s Ire: A LitRPG Adventure", "Some Author")) == "Archmage's Ire author"
    assert build_mam_query(soul) == "Soulsmith wight"
    # Search operators never reach the site.
    assert build_mam_query(BookRef("o", 'Kill @ "Will" | -Now', "A Bee")) == "Kill Will Now bee"


async def test_check_from_a_book_is_admin_only(tmp_path: Path) -> None:
    cfg = mam_settings(tmp_path, LOGIN_REQUIRED=True)
    ids = await wanted_library(cfg)
    upstream = Mam()
    upstream.results["Soulsmith wight"] = [torrent(77, "Soulsmith"), torrent(78, "Unsouled", series=("Cradle", "1"))]
    _, kid = await make_client(cfg, upstream)
    _, justin = await make_client(cfg, upstream)
    url = f"/api/books/{ids['Soulsmith']}"
    async with kid, justin:
        await sign_in(kid, "kid", "pw-kid")
        await sign_in(justin, "Justin", "pw-justin")
        assert (await kid.post(f"{url}/mam/search")).status_code == 403 and not upstream.requests
        assert (await kid.get("/api/availability/status")).json()["mam"] is None

        resp = await justin.post(f"{url}/mam/search")
        assert resp.status_code == 200, resp.text
        [hit] = resp.json()["hits"]
        assert hit["guid"] == "mam:77" and hit["info_url"] == "https://www.myanonamouse.net/t/77"
        assert hit["title"] == "Will Wight - Cradle 2 - Soulsmith [M4B], read by Travis Baldree"
        assert "cookie-1" not in resp.text and upstream.cookies == ["mam_id=cookie-1"]
        # Again too soon: answered without asking the site.
        assert (await justin.post(f"{url}/mam/search")).status_code == 429 and len(upstream.requests) == 1
        # Links only: there is nothing to send.
        assert (await justin.post(f"{url}/usenet/send", json={"guid": "mam:77"})).status_code == 503

        seen = (await kid.get(f"{url}/availability")).json()
        assert seen["hits"] == [] and "mam" not in seen["checks"]
        only = (await justin.get("/api/books/missing", params={"mam_only": "true"})).json()
        assert [(b["id"], b["mam_matches"]) for b in only] == [(ids["Soulsmith"], 1)]
        status = (await justin.get("/api/availability/status")).json()["mam"]
        assert status["wanted"] == 2 and status["checked"] == status["found"] == status["searches_today"] == 1


async def test_rolling_search_keeps_to_the_day_and_the_limit(tmp_path: Path) -> None:
    cfg = mam_settings(tmp_path)
    assert daily_target(1375, cfg) == 50 and daily_target(9000, cfg) == 70 and daily_target(0, cfg) == 0
    await wanted_library(cfg)
    upstream = Mam()
    transport = httpx.MockTransport(upstream)
    # Two wanted books over 28 days is one a day, however often the job runs.
    noon = datetime.now(timezone.utc)
    first = await rolling_search(cfg.db_path, cfg, transport, now=noon)
    assert first.searched == 1 and (await rolling_search(cfg.db_path, cfg, transport, now=noon)).searched == 0
    tomorrow = noon + timedelta(days=1)
    assert (await rolling_search(cfg.db_path, cfg, transport, now=tomorrow)).searched == 1
    # Both were checked in this pass: nothing until it is due again.
    assert (await rolling_search(cfg.db_path, cfg, transport, now=tomorrow + timedelta(days=1))).searched == 0
    assert len({r["text"] for r in upstream.requests}) == 2

    # The limit counts everything in the last 24 hours, across restarts.
    tight = cfg.model_copy(update={"MAM_SEARCHES_PER_DAY": 2})
    scan = await scan_recent(cfg.db_path, tight, transport)
    assert scan.searched == 0 and "daily limit" in (scan.stopped_early or "") and len(upstream.requests) == 2


async def test_requests_are_spaced(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(mam, "SPACING_SECONDS", 10.0)
    monkeypatch.setattr(mam, "_last_request", 0.0)
    cfg = mam_settings(tmp_path)
    await wanted_library(cfg)
    upstream = Mam()
    upstream.results[""] = [torrent(i, f"Other {i}", "Someone Else", None) for i in range(1, 151)]
    sleeps: list[float] = []

    async def sleep(seconds: float) -> None:
        sleeps.append(seconds)

    result = await scan_recent(cfg.db_path, cfg, httpx.MockTransport(upstream), sleep)
    assert result.searched == 2 and result.uploads_seen == 150 and result.found == 0 and not result.truncated
    assert [r["startNumber"] for r in upstream.requests] == ["0", "100"]
    assert len(sleeps) == 1 and 9 < sleeps[0] <= 10


async def test_recent_uploads_add_to_the_matches(tmp_path: Path) -> None:
    cfg = mam_settings(tmp_path)
    ids = await wanted_library(cfg)
    upstream = Mam()
    upstream.results["Soulsmith wight"] = [torrent(77, "Soulsmith")]
    upstream.results[""] = [torrent(90, "Soulsmith"), torrent(91, "Blackflame", series=("Cradle", "3")),
                            torrent(92, "Something Else", "Bob Else", None)]
    transport = httpx.MockTransport(upstream)
    async with open_db(cfg.db_path) as conn:
        await mam.check_book(conn, cfg, ids["Soulsmith"], transport)
    result = await scan_recent(cfg.db_path, cfg, transport)
    assert result.found == 2 and result.uploads_seen == 3
    hits = await rows(cfg.db_path, "SELECT guid FROM availability_hits ORDER BY guid")
    assert [h["guid"] for h in hits] == ["mam:77", "mam:90", "mam:91"]
    checks = {c["book_id"]: c["match_count"] for c in await rows(cfg.db_path, "SELECT * FROM availability_checks")}
    assert checks == {ids["Soulsmith"]: 2, ids["Blackflame"]: 1}
    today = datetime.now(timezone.utc)
    assert upstream.requests[-1]["startDate"] == (today - timedelta(days=2)).strftime("%Y-%m-%d")
    await scan_recent(cfg.db_path, cfg, transport)  # the next look starts where this one did
    assert upstream.requests[-1]["startDate"] >= (today - timedelta(hours=1)).strftime("%Y-%m-%d")


@pytest.mark.parametrize(("answer", "health"), [
    (httpx.Response(403, text="Forbidden"), "broken"),
    (httpx.Response(302, headers={"Location": "https://www.myanonamouse.net/login.php"}), "broken"),
    (httpx.Response(200, html="<html>Sign in</html>"), "broken"),
    (httpx.Response(429, text="slow down"), "degraded"),
    (httpx.Response(200, json={"surprise": 1}), "degraded"),
])
async def test_an_error_pauses_everything(tmp_path: Path, answer: httpx.Response, health: str) -> None:
    cfg = mam_settings(tmp_path)
    ids = await wanted_library(cfg)
    upstream = Mam()
    upstream.answer = answer
    transport = httpx.MockTransport(upstream)
    _, client = await make_client(cfg, upstream)
    async with client:
        resp = await client.post(f"/api/books/{ids['Soulsmith']}/mam/search", headers=M2M)
        assert resp.status_code == 502 and "cookie-1" not in resp.text
        assert (await client.post(f"/api/books/{ids['Soulsmith']}/mam/search", headers=M2M)).status_code == 429
    assert (await scan_recent(cfg.db_path, cfg, transport)).stopped_early
    assert len(upstream.requests) == 1  # one try, no retry, then silence
    assert not await rows(cfg.db_path, "SELECT * FROM availability_checks")  # still due later
    results = {r.provider_name: r.status for r in await run_health_checks(
        db_path=cfg.db_path, settings=cfg, transport=transport)}
    assert results["myanonamouse"] == health and len(upstream.requests) == 1  # health never asks the site

    upstream.answer = None
    fixed = cfg.model_copy(update={"MAM_ID": "cookie-2"})
    assert (await scan_recent(cfg.db_path, fixed, transport)).searched == 1  # a new cookie ends the pause


async def test_cookie_is_tested_saved_and_replaced(tmp_path: Path) -> None:
    cfg = make_settings(tmp_path)
    await wanted_library(cfg)
    upstream = Mam()
    _, client = await make_client(cfg, upstream)
    async with client:
        assert (await client.get("/api/availability/status", headers=M2M)).json()["mam"] is None
        assert (await rolling_search(cfg.db_path, cfg)).skipped and (await scan_recent(cfg.db_path, cfg)).skipped
        upstream.answer = httpx.Response(403)
        resp = await client.put("/api/settings/MAM_ID", json={"value": "bad", "test": True}, headers=M2M)
        assert resp.status_code == 400 and "refused the session" in resp.json()["detail"]
        upstream.answer, upstream.new_cookie = None, "cookie-b"
        resp = await client.put("/api/settings/MAM_ID", json={"value": "mam_id=cookie-a", "test": True}, headers=M2M)
        assert resp.status_code == 200, resp.text
    assert upstream.cookies[-1] == "mam_id=cookie-a"
    assert (await resolve_settings(cfg)).MAM_ID == "cookie-b"  # the replacement, not the one typed
    upstream.new_cookie = "cookie-c"
    eff = await resolve_settings(cfg)
    await scan_recent(cfg.db_path, eff, httpx.MockTransport(upstream))
    assert upstream.cookies[-1] == "mam_id=cookie-b"
    await scan_recent(cfg.db_path, eff, httpx.MockTransport(upstream))  # settings read before the change
    assert upstream.cookies[-1] == "mam_id=cookie-c"
