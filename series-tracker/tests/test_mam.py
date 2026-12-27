"""MyAnonamouse search (backend/mam.py). The real site is never called: every answer is a mock."""

from __future__ import annotations

import asyncio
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
from backend.jobs import _mam_summary, resolve_settings
from backend.mam import _covers, build_mam_query, daily_target, rolling_search, scan_recent, score_torrent
from backend.providers.mam import SEARCH_URL, parse_size, parse_torrent
from backend.providers.base import ProviderError
from backend.settings_store import clear_setting, save_setting, validate_setting
from tests.test_login import ABSLogin, make_client, sign_in
from tests.test_session3 import rows
from tests.test_session4 import M2M, make_settings
from tests.test_usenet import wanted_library

NOW = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S")


def torrent(tor_id: int, title: Any, author: str = "Will Wight", series: tuple[str, str] | None = ("Cradle", "2"),
            **extra: Any) -> dict[str, Any]:
    return {"id": tor_id, "title": title, "main_cat": 13, "author_info": json.dumps({"11": author}),
            "narrator_info": json.dumps({"5": "Travis Baldree"}),
            "series_info": json.dumps({"7": list(series)}) if series else "", "filetype": "m4b", "lang_code": "ENG",
            "size": "412.5 MiB", "added": NOW, "times_completed": 40, **extra}


class Mam(ABSLogin):
    """Sign-in mock plus MyAnonamouse's search endpoint."""

    def __init__(self) -> None:
        super().__init__()
        self.results: dict[str, list[dict[str, Any]]] = {}
        self.requests: list[dict[str, Any]] = []
        self.cookies: list[str] = []
        self.answer: httpx.Response | None = None
        self.new_cookie: str | None = None
        self.stuck = False  # always sends the first page

    def __call__(self, request: httpx.Request) -> Any:
        if request.url.host != "www.myanonamouse.net":
            return super().__call__(request)
        assert str(request.url) == SEARCH_URL and request.method == "POST"  # the only allowed endpoint
        body = json.loads(request.content)
        tor = body["tor"]
        assert "dlLink" not in body and 5 <= body["perpage"] <= 1000
        assert tor["main_cat"] == ["13"]  # audiobooks only
        self.requests.append(tor)
        self.cookies.append(request.headers["cookie"])
        if self.answer is not None:
            return self.answer
        found = self.results.get(tor["text"], [])
        headers = {"Set-Cookie": f"mam_id={self.new_cookie}; path=/; secure"} if self.new_cookie else {}
        if not found:
            return httpx.Response(200, json={"error": "Nothing returned, out of 0"}, headers=headers)
        found = [t for t in found if tor["startDate"] <= t["added"][:10] and (not tor["endDate"] or t["added"][:10] < tor["endDate"])]
        start, size = 0 if self.stuck else int(tor["startNumber"]), body["perpage"]
        return httpx.Response(200, json={"data": found[start:start + size], "total": start + size, "total_found": len(found)}, headers=headers)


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
    assert score(soul, "Soulsmith", author="Bob Wight", series=None) is None  # same surname, someone else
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

    for seq in (1.0, 2.0, 3.0):  # every book of a set, not just the ends of its range
        box = BookRef("c", name, "Matt Dinniman", name, sequence=seq)
        assert score(box, f"{name} 1-3", "Matt Dinniman", (name, "1-3"))
        assert score(box, f"{name} Books 1-3", "Matt Dinniman", (name, "1-3"))
    assert score(soul, "Soulsmith", tags="Abridged, fantasy") is None
    assert score(soul, "Soulsmith", tags="full cast") is None
    assert score(soul, "Soulsmith", tags="Unabridged, fantasy")
    assert build_mam_query(BookRef("t", "The Things They Carried", "Tim O\u2019Brien")) == "The Things They Carried O'Brien"
    assert build_mam_query(BookRef("m", "The Last Reaper", "Scott Moon, J.N. Chaney")) == "The Last Reaper"
    assert build_mam_query(BookRef("m", "Home", "Scott Moon, J.N. Chaney")) == "Home Moon"

    # The site keeps "Book 2" in its series field.
    hwfwm = "He Who Fights with Monsters"
    two = BookRef("h", f"{hwfwm}, Book 2", "Shirtaloon", hwfwm, sequence=2.0)
    assert score(two, f"{hwfwm} 2", "Shirtaloon", (hwfwm, "2")) and score(two, hwfwm, "Shirtaloon", (hwfwm, "2"))
    assert score(two, f"{hwfwm} 3", "Shirtaloon", (hwfwm, "3")) is None
    assert score(two, f"{hwfwm} 2", "Travis Deverell", (hwfwm, "2"))  # the name behind the pen name; all else agrees
    assert score(two, f"{hwfwm} 2", "Travis Deverell", None) is None
    assert score(BookRef("g", "The Book of Lost Things", "John Connolly"), "Lost Things", "John Connolly", None) is None
    assert score(BookRef("l", "The Dark Forest", "Cixin Liu"), "The Dark Forest", "Liu Cixin", None)
    assert score(soul, "Soulsmith", tags="Un-abridged")
    for position, expected in (("1-3, 5", True), ("1\u20133", True), ("1 to 3", True), ("3, 5", False), ("n/a", None)):
        assert _covers(position, 2.0) is expected

    jn = BookRef("j", "The Last Reaper", "J.N. Chaney, Scott Moon", None)
    assert score(jn, "The Last Reaper", "JN Chaney", None)
    assert build_mam_query(BookRef("a", "Archmage\u2019s Ire: A LitRPG Adventure", "Some Author")) == "Archmage's Ire Author"
    assert build_mam_query(soul) == "Soulsmith Wight"
    # Search operators never reach the site.
    assert build_mam_query(BookRef("o", 'Kill @ "Will" | -Now', "A Bee")) == "Kill Will Now Bee"


async def test_check_from_a_book_is_admin_only(tmp_path: Path) -> None:
    cfg = mam_settings(tmp_path, LOGIN_REQUIRED=True)
    ids = await wanted_library(cfg)
    upstream = Mam()
    upstream.results["Soulsmith Wight"] = [torrent(77, "Soulsmith"), torrent(78, "Unsouled", series=("Cradle", "1"))]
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
    assert daily_target(1400, cfg.model_copy(update={"MAM_SEARCHES_PER_DAY": 30})) == 15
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
    upstream.results["Soulsmith Wight"] = [torrent(77, "Soulsmith")]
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
    (httpx.Response(200, headers={"Content-Encoding": "gzip"}, stream=httpx.ByteStream(b"broken")), "degraded"),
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
    # A new cookie ends the pause after a refusal, not one for a site in trouble.
    assert (await scan_recent(cfg.db_path, fixed, transport)).searched == (1 if health == "broken" else 0)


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
    await scan_recent(cfg.db_path, cfg, httpx.MockTransport(upstream))
    assert upstream.cookies[-1] == "mam_id=cookie-b"
    await scan_recent(cfg.db_path, cfg, httpx.MockTransport(upstream))
    assert upstream.cookies[-1] == "mam_id=cookie-c"


async def test_a_cookie_cleared_or_replaced_meanwhile_stays_that_way(tmp_path: Path) -> None:
    cfg = make_settings(tmp_path)
    await wanted_library(cfg)
    upstream = Mam()
    upstream.new_cookie = "rotated"

    async def store(value: str | None) -> None:
        async with open_db(cfg.db_path) as conn:
            await (save_setting(conn, cfg, "MAM_ID", value, False) if value else clear_setting(conn, "MAM_ID"))
            await conn.commit()

    for later in (None, "new-one"):
        await store("old")

        async def answer(request: httpx.Request, later: str | None = later) -> httpx.Response:
            await store(later)  # an admin acts while the request is out
            return upstream(request)

        await scan_recent(cfg.db_path, cfg, httpx.MockTransport(answer))
        assert (await resolve_settings(cfg)).MAM_ID == (later or "")
    # Two mam_id cookies in one answer: the live one is kept.
    upstream.new_cookie = None
    upstream.answer = httpx.Response(200, json={"error": "Nothing returned, out of 0"}, headers=[
        ("Set-Cookie", "mam_id=deleted; path=/tor"), ("Set-Cookie", "mam_id=fresh; path=/")])
    await scan_recent(cfg.db_path, cfg, httpx.MockTransport(upstream))
    assert (await resolve_settings(cfg)).MAM_ID == "fresh"


async def test_one_bad_search_skips_the_book_and_two_pause(tmp_path: Path) -> None:
    cfg = mam_settings(tmp_path, MAM_PASS_DAYS=7)
    ids = await wanted_library(cfg)
    upstream = Mam()

    def one_bad(request: httpx.Request) -> Any:
        if b"Soulsmith" in request.content:
            upstream(request)
            return httpx.Response(200, json={"error": "syntax error"})
        return upstream(request)

    noon = datetime.now(timezone.utc)
    for day in range(3):
        await rolling_search(cfg.db_path, cfg, httpx.MockTransport(one_bad), now=noon + timedelta(days=day))
    assert sorted(r["text"] for r in upstream.requests) == ["Blackflame Wight", "Soulsmith Wight"]
    checks = {c["book_id"]: c["status"] for c in await rows(cfg.db_path, "SELECT * FROM availability_checks")}
    assert checks == {ids["Soulsmith"]: "error", ids["Blackflame"]: "none"}

    upstream.answer = httpx.Response(200, json={"surprise": 1})
    async with open_db(cfg.db_path) as conn:
        for expected in (None, "paused"):
            await conn.execute("DELETE FROM availability_checks")
            await conn.commit()
            with pytest.raises(ProviderError):
                await mam.check_book(conn, cfg, ids["Soulsmith"], httpx.MockTransport(upstream))
            paused = (await mam.mam_status(conn, cfg))["paused"]
            assert (paused is None) == (expected is None)


async def test_upload_matches_leave_the_book_due_and_survive_its_search(tmp_path: Path) -> None:
    cfg = mam_settings(tmp_path)
    ids = await wanted_library(cfg)
    upstream = Mam()
    added = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S")
    upstream.results[""] = [torrent(90, "Soulsmith", added=added)]
    transport = httpx.MockTransport(upstream)
    await scan_recent(cfg.db_path, cfg, transport)
    async with open_db(cfg.db_path) as conn:
        assert (await mam.mam_status(conn, cfg))["checked"] == 0
        assert len(await mam.sweep_candidates(conn, "mam", 28, 10)) == 2
        await mam.check_book(conn, cfg, ids["Soulsmith"], transport)  # not "too soon"; finds nothing itself
        assert [b.title for b in await mam.sweep_candidates(conn, "mam", 28, 10)] == ["Blackflame"]
    [check] = await rows(cfg.db_path, "SELECT status, match_count FROM availability_checks")
    assert check == {"status": "found", "match_count": 1}


async def test_nothing_leaks_to_others(tmp_path: Path) -> None:
    cfg = mam_settings(tmp_path, LOGIN_REQUIRED=True)
    ids = await wanted_library(cfg)
    upstream = Mam()
    upstream.results[""] = [torrent(90, "Soulsmith")]
    _, kid = await make_client(cfg, upstream)
    await scan_recent(cfg.db_path, cfg, httpx.MockTransport(upstream))
    async with kid:
        await sign_in(kid, "kid", "pw-kid")
        books = (await kid.get("/api/books/missing", params={"mam_only": "true"})).json()
        assert len(books) == 2 and all("mam_matches" not in b for b in books)
        assert "mam_matches" not in (await kid.get(f"/api/series/{ids['series']}")).text
    # Job results are on /api/health, which needs no sign-in: counts only.
    summary = _mam_summary(mam.MamResult(found=1, found_titles=["Soulsmith"], stopped_early="site said X"))
    assert "Soulsmith" not in str(summary) and "site said" not in str(summary)


async def test_testing_a_cookie_is_paced_too(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(mam, "SPACING_SECONDS", 10.0)
    monkeypatch.setattr(mam, "_last_request", 0.0)
    cfg = make_settings(tmp_path, MAM_SEARCHES_PER_DAY=2)
    await wanted_library(cfg)
    upstream = Mam()
    upstream.answer = httpx.Response(403)
    sleeps: list[float] = []

    async def sleep(seconds: float) -> None:
        sleeps.append(seconds)

    async with open_db(cfg.db_path) as conn:
        for error in (ProviderError, ProviderError, mam.MamUnavailable):
            with pytest.raises(error):
                await mam.test_cookie(conn, cfg, "bad", httpx.MockTransport(upstream), sleep)
    assert len(upstream.requests) == 2 and len(sleeps) == 1


async def test_a_refusal_never_replaces_the_cookie(tmp_path: Path) -> None:
    for name, key in (("saved", {}), ("nokey", {"SETTINGS_ENCRYPTION_KEY": ""}), ("badkey", {"SETTINGS_ENCRYPTION_KEY": "nope"})):
        cfg = mam_settings(tmp_path / name, **key)
        await wanted_library(cfg)
        upstream = Mam()
        transport = httpx.MockTransport(upstream)
        upstream.new_cookie = "new"
        await scan_recent(cfg.db_path, cfg, transport)  # a replacement that may not be savable
        expected = "new" if name == "saved" else "cookie-1"
        assert (await resolve_settings(cfg)).MAM_ID == expected
        upstream.answer = httpx.Response(302, headers={"Location": "/login.php", "Set-Cookie": "mam_id=anon; path=/"})
        for _ in range(3):
            await scan_recent(cfg.db_path, cfg, transport)
        assert len(upstream.requests) == 2  # refused once, then paused
        assert (await resolve_settings(cfg)).MAM_ID == expected
    # A struggling site's answer can still carry a good one.
    cfg = mam_settings(tmp_path / "busy")
    await wanted_library(cfg)
    upstream = Mam()
    upstream.answer = httpx.Response(503, headers={"Set-Cookie": "mam_id=next; path=/"})
    await scan_recent(cfg.db_path, cfg, httpx.MockTransport(upstream))
    await scan_recent(cfg.db_path, cfg, httpx.MockTransport(upstream))
    assert (await resolve_settings(cfg)).MAM_ID == "next" and len(upstream.requests) == 1


async def test_a_busy_site_during_a_cookie_test_pauses_the_jobs(tmp_path: Path) -> None:
    cfg = mam_settings(tmp_path)
    await wanted_library(cfg)
    upstream = Mam()
    transport = httpx.MockTransport(upstream)
    async with open_db(cfg.db_path) as conn:
        for answer, paused in ((httpx.Response(403), False), (httpx.Response(429), True)):
            upstream.answer = answer
            with pytest.raises(ProviderError):
                await mam.test_cookie(conn, cfg, "other", transport)
            assert ((await mam.mam_status(conn, cfg))["paused"] is not None) == paused


async def test_uploads_are_judged_again_and_failed_searches_stay_due(tmp_path: Path) -> None:
    cfg = mam_settings(tmp_path)
    ids = await wanted_library(cfg)
    upstream = Mam()
    transport = httpx.MockTransport(upstream)
    async with open_db(cfg.db_path) as conn:
        upstream.answer = httpx.Response(200, json={"error": "syntax error"})
        with pytest.raises(ProviderError):
            await mam.check_book(conn, cfg, ids["Soulsmith"], transport)
        upstream.answer = None
        upstream.results[""] = [torrent(90, "Soulsmith")]
        assert (await scan_recent(cfg.db_path, cfg, transport)).found == 1
        assert len(await mam.sweep_candidates(conn, "mam", 28, 10, failed_after_days=1)) == 2
        # The search returns the same upload, since corrected to German: the match goes.
        upstream.results["Soulsmith Wight"] = [torrent(90, "Soulsmith", lang_code="GER")]
        await mam.check_book(conn, cfg, ids["Soulsmith"], transport)
    assert not await rows(cfg.db_path, "SELECT * FROM availability_hits")


async def test_a_truncated_look_is_finished_next_time(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(mam, "RECENT_MAX_PAGES", 2)
    cfg = mam_settings(tmp_path)
    ids = await wanted_library(cfg)
    now = datetime.now(timezone.utc)
    days = [(now - timedelta(days=d)).strftime("%Y-%m-%d 00:00:01") for d in range(3)]
    upstream = Mam()
    upstream.results[""] = [torrent(1000 * d + i, "Other", "Someone Else", None, added=day)
                            for d, day in enumerate(days) for i in range(1, 81)]
    upstream.results[""].append(torrent(9000, "Blackflame", series=("Cradle", "3"), added=days[2]))
    transport = httpx.MockTransport(upstream)
    first = await scan_recent(cfg.db_path, cfg, transport)
    assert first.truncated and first.found == 0 and first.searched == 2
    second = await scan_recent(cfg.db_path, cfg, transport)
    third = await scan_recent(cfg.db_path, cfg, transport)
    assert second.found + third.found >= 1
    assert [h["book_id"] for h in await rows(cfg.db_path, "SELECT * FROM availability_hits")] == [ids["Blackflame"]]
    for _ in range(4):
        last = await scan_recent(cfg.db_path, cfg, transport)
    assert not last.truncated and not await rows(cfg.db_path, "SELECT * FROM mam_state WHERE key LIKE 'backlog%'")


async def test_health_bar_shows_it_to_admins_while_it_is_on(tmp_path: Path) -> None:
    cfg = mam_settings(tmp_path, LOGIN_REQUIRED=True)
    await wanted_library(cfg)
    upstream = Mam()
    upstream.answer = httpx.Response(500, text="account 12345")
    await scan_recent(cfg.db_path, cfg, httpx.MockTransport(upstream))
    await run_health_checks(db_path=cfg.db_path, settings=cfg, transport=httpx.MockTransport(upstream))
    off = cfg.model_copy(update={"MAM_ID": ""})
    for settings, who, shown in ((cfg, "Justin", True), (cfg, "kid", False), (off, "Justin", False)):
        _, client = await make_client(settings, upstream)
        async with client:
            await sign_in(client, who, f"pw-{who.lower()}")
            body = (await client.get("/api/providers/health")).text
            assert ("12345" in body) == ("myanonamouse" in body) == shown


def test_the_sites_own_example() -> None:
    t = parse_torrent({
        "id": "273200", "language": "1", "main_cat": "13", "category": "108", "size": "6324306932",
        "name": "Love at Stake series", "tags": "Love at Stake series unabridged 64\u2013128 Kbps Fiction mp3 m4a",
        "author_info": '{"8234": "Kerrelyn Sparks"}', "narrator_info": '{"1": "Abby Craden", "1220": "Deanna Hurst"}',
        "series_info": '{"67": ["Love at Stake", "01-16, 13.5"]}', "filetype": "m4a mp3", "bookmarked": None})
    assert t is not None and t.id == "273200" and t.size_bytes == 6324306932 and t.authors == ["Kerrelyn Sparks"]
    assert t.series == [("Love at Stake", "01-16, 13.5")] and t.filetype == "m4a mp3"
    assert _covers("01-16, 13.5", 5.0) and _covers("01-16, 13.5", 13.5) and not _covers("01-16, 13.5", 17.0)


async def test_a_repeated_page_stops_the_look(tmp_path: Path) -> None:
    cfg = mam_settings(tmp_path)
    await wanted_library(cfg)
    upstream = Mam()
    upstream.stuck = True
    upstream.results[""] = [torrent(i, "Other", "Someone Else", None) for i in range(1, 301)]
    result = await scan_recent(cfg.db_path, cfg, httpx.MockTransport(upstream))
    assert result.searched == 2 and "same page" in (result.stopped_early or "")


async def test_a_book_removed_meanwhile_is_skipped(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    cfg = mam_settings(tmp_path)
    ids = await wanted_library(cfg)
    upstream = Mam()
    upstream.results["Soulsmith Wight"] = [torrent(77, "Soulsmith")]
    upstream.results[""] = [torrent(91, "Blackflame", series=("Cradle", "3")), torrent(90, "Soulsmith")]

    async def remove(title: str) -> None:
        async with open_db(cfg.db_path) as conn:
            await conn.execute("DELETE FROM books WHERE id = ?", (ids[title],))
            await conn.commit()

    match = mam.match_uploads

    def slow_match(*args: Any) -> Any:  # runs in a thread, after the wanted books were read
        asyncio.run(remove("Blackflame"))
        return match(*args)

    monkeypatch.setattr(mam, "match_uploads", slow_match)
    await scan_recent(cfg.db_path, cfg, httpx.MockTransport(upstream))
    assert [h["guid"] for h in await rows(cfg.db_path, "SELECT * FROM availability_hits")] == ["mam:90"]

    async def answer(request: httpx.Request) -> Any:
        await remove("Soulsmith")
        return upstream(request)

    async with open_db(cfg.db_path) as conn:
        await mam.check_book(conn, cfg, ids["Soulsmith"], httpx.MockTransport(answer))
    assert not await rows(cfg.db_path, "SELECT * FROM availability_checks")


async def test_errors_are_kept_for_admins_and_the_missed_day_is_read_later(tmp_path: Path) -> None:
    cfg = mam_settings(tmp_path, LOGIN_REQUIRED=True)
    await wanted_library(cfg)
    upstream = Mam()
    transport = httpx.MockTransport(upstream)
    upstream.answer = httpx.Response(503, text="maintenance")
    result = await scan_recent(cfg.db_path, cfg, transport)
    assert result.failed == 1 and result.stopped_early
    await scan_recent(cfg.db_path, cfg, transport)  # paused: nothing is sent, and the list says so
    async with open_db(cfg.db_path) as conn:
        await conn.execute("DELETE FROM mam_state WHERE key LIKE 'paused%'")
        await conn.commit()
    upstream.answer = None
    upstream.results[""] = [torrent(90, "Soulsmith")]
    assert (await scan_recent(cfg.db_path, cfg, transport)).found == 1
    first, after = upstream.requests
    assert after["startDate"] == first["startDate"]  # the failed look didn't count as done
    _, client = await make_client(cfg, upstream)
    async with client:
        assert (await client.get("/api/mam/errors")).status_code == 401
        await sign_in(client, "kid", "pw-kid")
        assert (await client.get("/api/mam/errors")).status_code == 403
    _, admin = await make_client(cfg, upstream)
    async with admin:
        await sign_in(admin, "Justin", "pw-justin")
        errors = (await admin.get("/api/mam/errors")).json()  # kept after a good answer
    assert [(e["kind"], e["http_status"]) for e in errors] == [("recent", None), ("recent", 503)]
    assert "paused" in errors[0]["message"] and "maintenance" in errors[1]["message"]
    assert "cookie-1" not in str(errors)


async def later(cfg: Any, hours: float) -> None:
    """Time passes: everything stored about the site gets older."""
    async with open_db(cfg.db_path) as conn:
        shift = f"-{int(hours * 3600)} seconds"
        await conn.execute("UPDATE mam_errors SET occurred_at = datetime(occurred_at, ?)", (shift,))
        await conn.execute("UPDATE mam_state SET value = datetime(value, ?) WHERE key IN ('paused_until', 'off_at')", (shift,))
        await conn.commit()


async def mam_state(cfg: Any) -> dict[str, str]:
    return {r["key"]: r["value"] for r in await rows(cfg.db_path, "SELECT * FROM mam_state")}


async def test_waits_grow_and_six_failures_turn_it_off(tmp_path: Path) -> None:
    cfg = mam_settings(tmp_path, LOGIN_REQUIRED=True)
    ids = await wanted_library(cfg)
    upstream = Mam()
    upstream.answer = httpx.Response(503, text="maintenance")
    transport = httpx.MockTransport(upstream)
    for sent, wait in enumerate((25 / 60, 1, 3, 6, 12), start=1):
        await scan_recent(cfg.db_path, cfg, transport)
        await later(cfg, wait - 0.05)
        await scan_recent(cfg.db_path, cfg, transport)
        assert len(upstream.requests) == sent and "off_at" not in await mam_state(cfg)  # still waiting
        await later(cfg, 0.1)
    await scan_recent(cfg.db_path, cfg, transport)
    assert len(upstream.requests) == 6 and "6 searches failed" in (await mam_state(cfg))["off_reason"]

    await later(cfg, 100)  # it doesn't run out, and the site being back changes nothing
    upstream.answer = None
    for result in (await scan_recent(cfg.db_path, cfg, transport), await rolling_search(cfg.db_path, cfg, transport)):
        assert result.skipped == "off after repeated errors"
    async with open_db(cfg.db_path) as conn:
        with pytest.raises(mam.MamUnavailable, match="off after repeated errors"):
            await mam.check_book(conn, cfg, ids["Soulsmith"], transport)
    assert len(upstream.requests) == 6

    _, client = await make_client(cfg, upstream)
    async with client:
        await sign_in(client, "kid", "pw-kid")
        assert (await client.post("/api/mam/resume")).status_code == 403
    _, admin = await make_client(cfg, upstream)
    async with admin:
        await sign_in(admin, "Justin", "pw-justin")
        assert (await admin.get("/api/availability/status")).json()["mam"]["off"]["reason"]
        health = {p["provider_name"]: p for p in (await admin.get("/api/providers/health")).json()["providers"]}
        assert health["myanonamouse"]["status"] == "broken" and "turned off" in health["myanonamouse"]["error_message"]
        assert (await admin.post("/api/mam/resume")).json() == {"resumed": True}
        assert (await admin.post("/api/mam/resume")).json() == {"resumed": False}
        status = (await admin.get("/api/availability/status")).json()["mam"]
        assert status["off"] is None and status["paused"] is None
        assert len((await admin.get("/api/mam/errors")).json()) >= 6  # still listed
    upstream.answer = httpx.Response(503)
    await scan_recent(cfg.db_path, cfg, transport)
    assert len(upstream.requests) == 7 and "off_at" not in await mam_state(cfg)  # counted from zero


@pytest.mark.parametrize("status", [403, 429])
async def test_two_serious_errors_turn_it_off(tmp_path: Path, status: int) -> None:
    cfg = mam_settings(tmp_path)
    await wanted_library(cfg)
    upstream = Mam()
    upstream.answer = httpx.Response(status)
    transport = httpx.MockTransport(upstream)
    await scan_recent(cfg.db_path, cfg, transport)
    await later(cfg, 49)  # too long ago to count with the next one
    await scan_recent(cfg.db_path, cfg, transport)
    assert "off_at" not in await mam_state(cfg)
    await later(cfg, 25)
    await scan_recent(cfg.db_path, cfg, transport)
    assert len(upstream.requests) == 3 and "off_at" in await mam_state(cfg)
    # A tested new key is saved but doesn't turn it on; only a wait the site needs stops the test.
    upstream.answer = None
    async with open_db(cfg.db_path) as conn:
        if status == 429:
            with pytest.raises(mam.MamUnavailable, match="about 12 hours"):
                await mam.test_cookie(conn, cfg, "cookie-2", transport)
            await mam.resume(conn)
            await conn.commit()
            assert (await mam.mam_status(conn, cfg))["paused"]  # the wait still runs out
        else:
            await mam.test_cookie(conn, cfg, "cookie-2", transport)
            assert (await mam.mam_status(conn, cfg))["off"]


async def test_key_tests_and_new_keys_respect_the_site(tmp_path: Path) -> None:
    cfg = mam_settings(tmp_path)
    await wanted_library(cfg)
    upstream = Mam()
    transport = httpx.MockTransport(upstream)
    async with open_db(cfg.db_path) as conn:
        upstream.answer = httpx.Response(403)
        for _ in range(7):
            with pytest.raises(ProviderError):
                await mam.test_cookie(conn, cfg, "typo", transport)
        assert "off_at" not in await mam_state(cfg)  # tests don't count
        upstream.answer = httpx.Response(429)
        with pytest.raises(ProviderError):
            await mam.test_cookie(conn, cfg, "good", transport)
        sent = len(upstream.requests)
        upstream.answer = None
        with pytest.raises(mam.MamUnavailable, match="Try again in about 12 hours"):
            await mam.test_cookie(conn, cfg, "good", transport)
    other = cfg.model_copy(update={"MAM_ID": "cookie-2"})
    assert "paused" in ((await scan_recent(cfg.db_path, other, transport)).stopped_early or "")
    assert len(upstream.requests) == sent


async def test_books_the_site_cant_answer_for_dont_turn_it_off(tmp_path: Path) -> None:
    cfg = mam_settings(tmp_path)
    ids = await wanted_library(cfg)
    upstream = Mam()
    transport = httpx.MockTransport(upstream)
    odd, down = httpx.Response(200, json={"error": "syntax error"}), httpx.Response(503)

    async def look(title: str, answer: httpx.Response | None) -> None:
        upstream.answer = answer
        await later(cfg, 1)
        async with open_db(cfg.db_path) as conn:
            await conn.execute("DELETE FROM availability_checks")  # as if every search were a new book
            await conn.commit()
            try:
                await mam.check_book(conn, cfg, ids[title], transport)
            except ProviderError:
                assert answer is not None

    for _ in range(8):  # eight odd books, each followed by a search that works
        await look("Soulsmith", odd)
        await look("Blackflame", None)
    assert "off_at" not in await mam_state(cfg)
    assert len(await rows(cfg.db_path, "SELECT 1 FROM mam_errors")) == 8  # still listed

    for _ in range(6):  # outages count, also when searches work in between
        assert "off_at" not in await mam_state(cfg)
        await look("Soulsmith", down)
        if "off_at" not in await mam_state(cfg):
            await look("Blackflame", None)
    assert "6 searches failed" in (await mam_state(cfg))["off_reason"]


async def test_error_answers_with_no_working_search_still_turn_it_off(tmp_path: Path) -> None:
    cfg = mam_settings(tmp_path)
    ids = await wanted_library(cfg)
    upstream = Mam()
    upstream.answer = httpx.Response(200, json={"error": "syntax error"})
    for _ in range(6):
        assert "off_at" not in await mam_state(cfg)
        async with open_db(cfg.db_path) as conn:
            await conn.execute("DELETE FROM availability_checks")
            await conn.commit()
            with pytest.raises(ProviderError):
                await mam.check_book(conn, cfg, ids["Soulsmith"], httpx.MockTransport(upstream))
        # Six within 48 hours, although the waits grow to 6 hours.
        await later(cfg, 7)
    assert "6 searches failed" in (await mam_state(cfg))["off_reason"]
