"""Offline tests for Session 4: API, auth, audit, dispatcher, jobs, scheduler, calendar."""

from __future__ import annotations

import json
import time
import uuid
from datetime import date, datetime, timezone
from pathlib import Path
from typing import Any

import httpx
import jwt
import pytest
from cryptography.fernet import Fernet
from cryptography.hazmat.primitives.asymmetric import rsa

from backend import dispatcher
from backend.catalog_sync import sync_catalog
from backend.config import Settings
from backend.db import init_db, open_db
from backend.events import queue_event
from backend.jobs import job_backup, job_backup_verify, job_release_check
from backend.main import create_app
from tests.test_session3 import NO_LIMIT, dcc_catalogue, router, rows, seed

TODAY = date(2026, 12, 19)
SECRET = "m2m-secret-for-tests"
M2M = {"X-Api-Write-Secret": SECRET}
TEAM = "https://family.cloudflareaccess.com"
AUD = "aud-tag-123"


# -- fixtures -----------------------------------------------------------------------------------


def make_settings(tmp_path: Path, **extra: Any) -> Settings:
    values: dict[str, Any] = dict(
        _env_file=None, SQLITE_DB_PATH=str(tmp_path / "data" / "tracker.db"), AUDIBLE_REGIONS="us",
        HARDCOVER_API_KEY="", GOOGLE_BOOKS_API_KEY="", SETTINGS_ENCRYPTION_KEY=Fernet.generate_key().decode(),
        API_WRITE_SECRET=SECRET, CALENDAR_TOKEN="cal-token-abc", ABS_URL="https://abs.example",
        ABS_API_TOKEN="admin-token", ABS_LIBRARY_ID="lib", WEBHOOK_URL="", LOGIN_REQUIRED=False, QUIET_HOURS="", TZ="America/Los_Angeles",
    )
    values.update(extra)
    return Settings(**values)


class Upstream:
    """Mock for every outbound host the API touches (ABS /api/me, Access certs, webhooks)."""

    def __init__(self) -> None:
        self.users = {"admin-token": {"id": "usr-admin", "username": "Justin"},
                      "kid-token": {"id": "usr-kid", "username": "Kid"}}
        self.jwks: dict[str, Any] = {"keys": []}
        self.webhooks: list[httpx.Request] = []
        self.webhook_status = 200

    def __call__(self, request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/api/me"):
            token = request.headers.get("Authorization", "").removeprefix("Bearer ")
            user = self.users.get(token)
            return httpx.Response(200, json=user) if user else httpx.Response(401)
        if request.url.path == "/cdn-cgi/access/certs":
            return httpx.Response(200, json=self.jwks)
        if request.url.host in ("ntfy.sh", "discord.com", "api.pushover.net"):
            self.webhooks.append(request)
            return httpx.Response(self.webhook_status)
        return httpx.Response(404)


@pytest.fixture
def upstream() -> Upstream:
    return Upstream()


async def make_client(cfg: Settings, upstream: Upstream) -> tuple[Any, httpx.AsyncClient]:
    await init_db(cfg.db_path)
    app = create_app(cfg, start_scheduler=False, transport=httpx.MockTransport(upstream))
    client = httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://tracker")
    return app, client


async def seeded(cfg: Settings) -> dict[str, str]:
    """DCC with book 1 owned; the catalog sync adds 2, 2.5, 3 (missing), 4 (upcoming), 5 (TBA)."""
    ids = await seed(cfg.db_path, "Matt Dinniman", "Dungeon Crawler Carl",
                     [{"title": "Dungeon Crawler Carl", "sequence": "1", "asin": "A1"}])
    await sync_catalog(settings=cfg, transport=router(dcc_catalogue()), provider_kwargs=NO_LIMIT, today=TODAY,
                       fetch_covers=False)
    return ids


# -- auth ---------------------------------------------------------------------------------------


def _rsa_jwks() -> tuple[Any, dict[str, Any]]:
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    jwk = json.loads(jwt.algorithms.RSAAlgorithm.to_jwk(key.public_key()))
    jwk.update(kid="k1", alg="RS256", use="sig")
    return key, {"keys": [jwk]}


def _token(key: Any, **claims: Any) -> str:
    now = int(time.time())
    body = {"aud": [AUD], "iss": TEAM, "iat": now, "exp": now + 300, "email": "justin@example.com", **claims}
    return jwt.encode(body, key, algorithm="RS256", headers={"kid": "k1"})


async def test_mutations_need_access_jwt_or_write_secret(tmp_path: Path, upstream: Upstream) -> None:
    key, upstream.jwks = _rsa_jwks()
    cfg = make_settings(tmp_path, CF_ACCESS_AUD=AUD, CF_ACCESS_TEAM_DOMAIN=TEAM)
    ids = await seeded(cfg)
    _, client = await make_client(cfg, upstream)
    body = {"ids": [ids["series"]], "changes": {"include_novellas": False}}
    async with client:
        assert (await client.put("/api/series/bulk", json=body)).status_code == 401
        assert (await client.put("/api/series/bulk", json=body,
                                 headers={"X-Api-Write-Secret": "wrong"})).status_code == 401
        bad_aud = _token(key, aud=["someone-else"])
        assert (await client.put("/api/series/bulk", json=body,
                                 headers={"Cf-Access-Jwt-Assertion": bad_aud})).status_code == 403
        expired = _token(key, exp=int(time.time()) - 10)
        assert (await client.put("/api/series/bulk", json=body,
                                 headers={"Cf-Access-Jwt-Assertion": expired})).status_code == 403
        forged = jwt.encode({"aud": AUD, "iss": TEAM, "email": "x@y"}, "secret", algorithm="HS256",
                            headers={"kid": "k1"})
        assert (await client.put("/api/series/bulk", json=body,
                                 headers={"Cf-Access-Jwt-Assertion": forged})).status_code == 403
        ok = await client.put("/api/series/bulk", json=body, headers={"Cf-Access-Jwt-Assertion": _token(key)})
        assert ok.status_code == 200 and ok.json() == {"updated": 1}
        # Reads stay open (Zero Trust guards them at the edge).
        assert (await client.get("/api/series")).status_code == 200
    audit = await rows(cfg.db_path, "SELECT * FROM override_audit")
    assert [(a["entity_type"], a["field"], a["old_value"], a["new_value"], a["actor"]) for a in audit] == [
        ("series", "include_novellas", "1", "0", "justin@example.com")]


async def test_writes_refused_when_no_auth_is_configured(tmp_path: Path, upstream: Upstream) -> None:
    cfg = make_settings(tmp_path, API_WRITE_SECRET="")
    _, client = await make_client(cfg, upstream)
    async with client:
        resp = await client.post("/api/sync/trigger", json={"job": "flush"}, headers=M2M)
    assert resp.status_code == 503


# -- settings -----------------------------------------------------------------------------------


async def test_settings_are_write_only_and_audited_without_values(tmp_path: Path, upstream: Upstream) -> None:
    cfg = make_settings(tmp_path)
    _, client = await make_client(cfg, upstream)
    async with client:
        resp = await client.put("/api/settings/HARDCOVER_API_KEY", json={"value": "hc-secret-value"}, headers=M2M)
        assert resp.status_code == 200
        assert (await client.put("/api/settings/QUIET_HOURS", json={"value": "25:00-07:00"},
                                 headers=M2M)).status_code == 422
        assert (await client.put("/api/settings/NOT_A_KEY", json={"value": "x"}, headers=M2M)).status_code == 404
        assert (await client.put("/api/settings/DIGEST_CRON", json={"value": "0 9 * * SAT"},
                                 headers=M2M)).status_code == 200
        # Test & Save for a webhook sends a test message before saving.
        resp = await client.put("/api/settings/WEBHOOK_URL", json={"value": "https://ntfy.sh/topic-xyz", "test": True},
                                headers=M2M)
        assert resp.status_code == 200 and len(upstream.webhooks) == 1
        upstream.webhook_status = 500
        resp = await client.put("/api/settings/WEBHOOK_URL", json={"value": "https://ntfy.sh/other", "test": True},
                                headers=M2M)
        assert resp.status_code == 400 and "ntfy.sh" not in resp.text
        meta = {m["key"]: m for m in (await client.get("/api/settings")).json()}
    assert "hc-secret-value" not in json.dumps(meta)
    assert meta["HARDCOVER_API_KEY"] == {**meta["HARDCOVER_API_KEY"], "configured": True, "source": "db"}
    assert "value" not in meta["HARDCOVER_API_KEY"] and "value" not in meta["WEBHOOK_URL"]
    assert meta["DIGEST_CRON"]["value"] == "0 9 * * SAT"
    assert meta["WEBHOOK_URL"]["last_verified_at"] is not None
    stored = await rows(cfg.db_path, "SELECT encrypted_value FROM app_settings WHERE key = 'HARDCOVER_API_KEY'")
    assert "hc-secret-value" not in stored[0]["encrypted_value"]
    audit = await rows(cfg.db_path, "SELECT * FROM override_audit WHERE entity_type = 'setting'")
    assert {a["entity_id"] for a in audit} == {"HARDCOVER_API_KEY", "DIGEST_CRON", "WEBHOOK_URL"}
    assert all(a["old_value"] is None and a["new_value"] is None and a["actor"] == "m2m" for a in audit)


# -- library ------------------------------------------------------------------------------------


async def test_library_reads(tmp_path: Path, upstream: Upstream) -> None:
    cfg = make_settings(tmp_path)
    ids = await seeded(cfg)
    _, client = await make_client(cfg, upstream)
    async with client:
        stats = (await client.get("/api/dashboard/stats")).json()
        missing = (await client.get("/api/books/missing")).json()
        upcoming = (await client.get("/api/books/upcoming")).json()
        tba = (await client.get("/api/books/upcoming", params={"bucket": "tba"})).json()
        series = (await client.get("/api/series", params={"has_missing": True})).json()
        detail = (await client.get(f"/api/series/{ids['series']}")).json()
        hits = (await client.get("/api/search", params={"q": 'anarch"* (cook'})).json()
        nothing = (await client.get("/api/search", params={"q": "***"})).json()
        history = (await client.get(f"/api/books/{missing[0]['id']}/date-history")).json()
        assert (await client.get(f"/api/series/{uuid.uuid4()}")).status_code == 404
    assert stats["missing"] == 3 and stats["upcoming"] == 1 and stats["tba"] == 1 and stats["owned"] == 1
    assert [b["sequence"] for b in missing] == ["2", "2.5", "3"]
    assert [b["sequence"] for b in upcoming] == ["4", "5"] and [b["sequence"] for b in tba] == ["5"]
    assert series[0]["missing_count"] == 3 and series[0]["owned_count"] == 1 and series[0]["upcoming_count"] == 2
    assert [b["sequence"] for b in detail["books"]] == ["1", "2", "2.5", "3", "4", "5"]
    assert detail["books"][0]["wanted"] == 0 and detail["books"][1]["wanted"] == 1
    assert hits and hits[0]["book_title"] == "The Dungeon Anarchist's Cookbook"
    assert nothing == []
    assert history["history"][0]["new_date"] == "2020-01-01" and history["slip_count"] == 0


async def test_book_actions_are_audited(tmp_path: Path, upstream: Upstream) -> None:
    cfg = make_settings(tmp_path)
    await seeded(cfg)
    book2 = (await rows(cfg.db_path, "SELECT id FROM books WHERE asin = 'A2'"))[0]["id"]
    book3 = (await rows(cfg.db_path, "SELECT id FROM books WHERE asin = 'A3'"))[0]["id"]
    async with open_db(cfg.db_path) as conn:
        await conn.execute("UPDATE books SET match_confidence = 'needs_review' WHERE id = ?", (book3,))
        await conn.commit()
    _, client = await make_client(cfg, upstream)
    async with client:
        assert (await client.post(f"/api/books/{book2}/pending-ingest", headers=M2M)).status_code == 200
        missing = [b["id"] for b in (await client.get("/api/books/missing")).json()]
        assert book2 not in missing
        assert (await client.delete(f"/api/books/{book2}/pending-ingest", headers=M2M)).status_code == 200
        assert (await client.post(f"/api/books/{book2}/ignore", json={"ignored": True}, headers=M2M)).status_code == 200
        assert (await client.post(f"/api/books/{book2}/pending-ingest", headers=M2M)).status_code == 409
        assert (await client.post(f"/api/books/{book2}/review", json={"decision": "owned"},
                                  headers=M2M)).status_code == 409
        assert (await client.post(f"/api/books/{book3}/review", json={"decision": "owned"},
                                  headers=M2M)).status_code == 200
        audit = (await client.get("/api/audit", params={"entity_type": "book", "entity_id": book2})).json()
    assert [a["field"] for a in reversed(audit)] == ["ownership_status", "pending_ingest_at", "ownership_status",
                                                     "pending_ingest_at", "ownership_status"]
    status = {r["id"]: r for r in await rows(cfg.db_path, "SELECT * FROM books WHERE id IN (?, ?)", (book2, book3))}
    assert status[book2]["ownership_status"] == "ignored"
    assert status[book3]["ownership_status"] == "owned" and status[book3]["match_confidence"] == "exact"


async def test_series_settings_routes(tmp_path: Path, upstream: Upstream) -> None:
    cfg = make_settings(tmp_path)
    ids = await seeded(cfg)
    _, client = await make_client(cfg, upstream)
    sid = ids["series"]
    async with client:
        assert (await client.put(f"/api/series/{sid}/edition-preference", json={"edition_preference": "both"},
                                 headers=M2M)).status_code == 200
        assert (await client.put(f"/api/series/{sid}/aliases", json={"aliases": [" DCC ", "DCC", ""]},
                                 headers=M2M)).json()["aliases"] == ["DCC"]
        assert (await client.put(f"/api/series/{sid}/provider-ids", json={"audible_series_asin": "bad"},
                                 headers=M2M)).status_code == 422
        assert (await client.put(f"/api/series/{sid}/provider-ids", json={"audible_series_asin": "B0ABCDEFGH"},
                                 headers=M2M)).status_code == 200
        assert (await client.put("/api/series/bulk", json={"ids": [sid, "nope"], "changes": {"is_completed": True}},
                                 headers=M2M)).status_code == 404
        assert (await client.put("/api/authors/bulk", json={"ids": [ids["author"]], "changes": {"ignored": True}},
                                 headers=M2M)).status_code == 200
        export = (await client.get("/api/export/overrides")).json()
    series = (await rows(cfg.db_path, "SELECT * FROM series WHERE id = ?", (sid,)))[0]
    assert series["edition_preference"] == "both" and series["mapping_locked"] == 1
    assert series["audible_series_asin"] == "B0ABCDEFGH" and series["is_completed"] == 0  # 404 rolled back
    assert export["series"][0]["aliases_json"] == '["DCC"]' and export["authors"][0]["ignored"] == 1


async def test_covers_only_from_the_cover_folder(tmp_path: Path, upstream: Upstream) -> None:
    cfg = make_settings(tmp_path)
    await seeded(cfg)
    book = (await rows(cfg.db_path, "SELECT id FROM books WHERE asin = 'A2'"))[0]["id"]
    secret = tmp_path / "secret.txt"
    secret.write_text("nope")
    cfg.covers_dir.mkdir(parents=True, exist_ok=True)
    good = cfg.covers_dir / f"{book}.jpg"
    good.write_bytes(b"\xff\xd8jpeg")
    _, client = await make_client(cfg, upstream)
    async with client:
        async with open_db(cfg.db_path) as conn:
            await conn.execute("UPDATE books SET cover_path = ? WHERE id = ?", (str(secret), book))
            await conn.commit()
        assert (await client.get(f"/api/covers/{book}")).status_code == 404
        async with open_db(cfg.db_path) as conn:
            await conn.execute("UPDATE books SET cover_path = ? WHERE id = ?", (str(good), book))
            await conn.commit()
        resp = await client.get(f"/api/covers/{book}")
        assert resp.status_code == 200 and resp.content == b"\xff\xd8jpeg"
        assert (await client.get("/api/covers/..%2F..%2Fsecret")).status_code == 404


# -- profiles & up next -------------------------------------------------------------------------


async def test_profiles_and_up_next(tmp_path: Path, upstream: Upstream) -> None:
    cfg = make_settings(tmp_path)
    await seeded(cfg)
    _, client = await make_client(cfg, upstream)
    async with client:
        bad = await client.post("/api/profiles", json={"display_name": "Kid", "token": "wrong-token"}, headers=M2M)
        assert bad.status_code == 400
        made = await client.post("/api/profiles", json={"display_name": "Kid", "token": "kid-token"}, headers=M2M)
        assert made.status_code == 201
        dup = await client.post("/api/profiles", json={"display_name": "Kid 2", "token": "kid-token"}, headers=M2M)
        assert dup.status_code == 409
        profiles = (await client.get("/api/profiles")).json()
        assert "kid-token" not in json.dumps(profiles)
        kid = made.json()["id"]
        assert (await client.post(f"/api/profiles/{kid}/test", headers=M2M)).json()["ok"] is True
        # Kid finished book 1 last week: Up Next says get book 2 (missing, released).
        async with open_db(cfg.db_path) as conn:
            item = (await (await conn.execute("SELECT abs_item_id FROM books WHERE asin = 'A1'")).fetchone())[0]
            await conn.execute("INSERT INTO owned_items (abs_item_id, title, author_name) VALUES (?, 'DCC', 'MD')",
                               (item,))
            await conn.execute(
                "INSERT INTO profile_progress (profile_id, abs_item_id, progress, is_finished, last_listened_at) "
                "VALUES (?, ?, 1.0, 1, ?)", (kid, item, int(time.time() * 1000) - 7 * 86400000))
            await conn.commit()
        nxt = (await client.get("/api/up-next", params={"profile_id": kid})).json()
        assert (await client.delete(f"/api/profiles/{kid}", headers=M2M)).status_code == 200
    assert nxt["series"][0]["next"]["sequence"] == "2" and nxt["series"][0]["next"]["action"] == "get"
    assert await rows(cfg.db_path, f"SELECT * FROM app_settings WHERE key = 'ABS_PROFILE_TOKEN_{kid}'") == []


# -- dispatcher ---------------------------------------------------------------------------------


async def bid(cfg: Settings, asin: str) -> str:
    return (await rows(cfg.db_path, "SELECT id FROM books WHERE asin = ?", (asin,)))[0]["id"]


async def _queue(cfg: Settings, event_type: str, **parts: Any) -> None:
    async with open_db(cfg.db_path) as conn:
        await queue_event(conn, event_type, {"title": parts.get("title", "T"), "series": "S", "provider": "audible",
                                             "status": "broken"}, **parts)
        await conn.commit()


async def test_hybrid_routing_quiet_hours_and_retries(tmp_path: Path) -> None:
    cfg = make_settings(tmp_path, WEBHOOK_URL="https://ntfy.sh/private-topic", QUIET_HOURS="22:00-07:00")
    await seeded(cfg)
    async with open_db(cfg.db_path) as conn:  # start from an empty queue (the first sync queued its own digest)
        await conn.execute("UPDATE notifications_log SET delivery_status = 'sent' WHERE delivery_status = 'queued'")
        await conn.commit()
    await _queue(cfg, "released_today", book_id=None, release_date="2026-12-19", title="Out")
    await _queue(cfg, "date_changed", book_id=await bid(cfg, "A2"), new_date="2027-01-02")
    sent: list[tuple[str, str]] = []

    async def sender(event_type: str, title: str, body: str) -> None:
        sent.append((event_type, body))

    night = datetime(2026, 12, 19, 7, 30, tzinfo=timezone.utc)  # 23:30 Pacific
    morning = datetime(2026, 12, 19, 16, 0, tzinfo=timezone.utc)  # 08:00 Pacific
    async with open_db(cfg.db_path) as conn:
        held = await dispatcher.flush(conn, cfg, now=night, sender=sender)
        assert held.held_for_quiet_hours and not sent
        result = await dispatcher.flush(conn, cfg, now=morning, sender=sender)
    # Hybrid: released_today goes now; date_changed waits for the digest.
    assert result.sent == 1 and sent[0][0] == "released_today"

    async def broken(event_type: str, title: str, body: str) -> None:
        raise httpx.ConnectError("boom https://ntfy.sh/private-topic")

    await _queue(cfg, "provider_degraded", provider="hardcover", last_healthy_at="x")
    async with open_db(cfg.db_path) as conn:
        now = morning
        for _ in range(5):
            await dispatcher.flush(conn, cfg, now=now, sender=broken)
            now = now.replace(hour=now.hour + 1)
    row = (await rows(cfg.db_path, "SELECT * FROM notifications_log WHERE event_type = 'provider_degraded'"))[0]
    assert row["delivery_status"] == "failed" and row["attempts"] == 5
    assert row["last_error"] == "ConnectError" and "ntfy" not in row["last_error"]
    async with open_db(cfg.db_path) as conn:
        assert await dispatcher.retry(conn, row["id"])
        assert (await dispatcher.flush(conn, cfg, now=now, sender=sender)).sent == 1


async def test_digest_groups_events_and_marks_them_sent(tmp_path: Path) -> None:
    cfg = make_settings(tmp_path, WEBHOOK_URL="https://ntfy.sh/topic")
    await seeded(cfg)
    b1, b2, b3 = await bid(cfg, "A2"), await bid(cfg, "A3"), await bid(cfg, "A25")
    await _queue(cfg, "date_changed", book_id=b1, new_date="2027-01-02", title="Book One")
    await _queue(cfg, "released_today", book_id=b3, release_date="2026-12-19")  # instant in hybrid
    async with open_db(cfg.db_path) as conn:  # the first sync's announcement rows were suppressed
        await conn.execute("UPDATE notifications_log SET delivery_status = 'queued' WHERE event_type = "
                           "'new_announcement' AND book_id = ?", (b2,))
        await conn.execute("UPDATE notifications_log SET delivery_status = 'sent' WHERE event_type = "
                           "'new_announcement' AND book_id <> ?", (b2,))
        await conn.commit()
    bodies: list[str] = []

    async def sender(event_type: str, title: str, body: str) -> None:
        bodies.append(body)

    async with open_db(cfg.db_path) as conn:
        result = await dispatcher.run_digest(conn, cfg, sender=sender)
        again = await dispatcher.run_digest(conn, cfg, sender=sender)
    assert result.sent == 1 and again.sent == 0
    assert "Release dates changed (1)" in bodies[0] and "New books announced (1)" in bodies[0]
    statuses = {r["event_type"]: r["delivery_status"] for r in await rows(
        cfg.db_path, "SELECT event_type, delivery_status FROM notifications_log WHERE book_id IN (?, ?, ?)", (b1, b2, b3))}
    assert statuses == {"date_changed": "sent", "new_announcement": "sent", "released_today": "queued"}


async def test_webhook_formats(upstream: Upstream) -> None:
    transport = httpx.MockTransport(upstream)
    await dispatcher.make_sender("https://discord.com/api/webhooks/1/abc", transport)("x", "Title", "Body")
    await dispatcher.make_sender("https://api.pushover.net/1/messages.json?token=t&user=u", transport)("x", "T", "B")
    await dispatcher.make_sender("https://ntfy.sh/topic", transport)("x", "Out today", "Book")
    discord, pushover, ntfy = upstream.webhooks
    assert json.loads(discord.content) == {"content": "**Title**\nBody"}
    assert pushover.url.query == b"" and b"token=t" in pushover.content and b"message=B" in pushover.content
    assert ntfy.headers["Title"] == "Out today" and ntfy.content == b"Book"
    assert dispatcher.in_quiet_hours("22:00-07:00", datetime(2026, 1, 1, 6, 59))
    assert not dispatcher.in_quiet_hours("22:00-07:00", datetime(2026, 1, 1, 7, 0))
    assert dispatcher.in_quiet_hours("01:00-05:00", datetime(2026, 1, 1, 3, 0))


# -- jobs ---------------------------------------------------------------------------------------


async def test_release_check_alerts_once_for_books_out_today(tmp_path: Path) -> None:
    cfg = make_settings(tmp_path)
    await seeded(cfg)
    out_day = date(2027, 3, 1)  # book 4's date
    assert (await job_release_check(cfg, today=out_day))["released_today"] == 1
    assert (await job_release_check(cfg, today=out_day))["released_today"] == 0
    book4 = (await rows(cfg.db_path, "SELECT release_status FROM books WHERE asin = 'A4'"))[0]
    assert book4["release_status"] == "released"


async def test_backup_snapshot_prune_and_verify(tmp_path: Path) -> None:
    cfg = make_settings(tmp_path, BACKUP_RETENTION_DAYS=14)
    await seeded(cfg)
    cfg.backups_dir.mkdir(parents=True, exist_ok=True)
    (cfg.backups_dir / "tracker-20261101.db").write_bytes(b"old")
    result = await job_backup(cfg, today=TODAY)
    assert result == {"snapshot": "tracker-20261219.db", "pruned": 1}
    assert (await job_backup_verify(cfg))["status"] == "passed"
    # The live database grows a lot after the snapshot: the check fails and alerts.
    async with open_db(cfg.db_path) as conn:
        for i in range(50):
            await conn.execute("INSERT INTO authors (id, name, normalized_name) VALUES (?, ?, ?)",
                               (str(uuid.uuid4()), f"A{i}", f"a{i}"))
        await conn.commit()
    failed = await job_backup_verify(cfg)
    assert failed["status"] == "failed" and "authors" in failed["error"]
    alerts = await rows(cfg.db_path, "SELECT * FROM notifications_log WHERE event_type = 'backup_failed'")
    assert len(alerts) == 1
    _, client = await make_client(cfg, Upstream())
    async with client:
        status = (await client.get("/api/backups/status")).json()
    assert status["status"] == "red" and status["recent_checks"][0]["status"] == "failed"


def test_scheduler_has_every_job(tmp_path: Path) -> None:
    from backend.scheduler import JobRunner, build_scheduler

    cfg = make_settings(tmp_path, DIGEST_CRON="0 8 * * SUN")
    scheduler = build_scheduler(cfg, JobRunner(cfg))
    jobs = {j.id: j for j in scheduler.get_jobs()}
    assert set(jobs) == {"abs_sync", "health", "catalog_sync", "release_check", "narrator_scan", "digest", "flush",
                         "backup", "backup_verify", "usenet_sweep", "mam_search", "mam_recent"}
    assert "minute='10,40'" in str(jobs["mam_search"].trigger)
    assert "hour='3', minute='5'" in str(jobs["usenet_sweep"].trigger)
    assert "day_of_week='sun'" in str(jobs["digest"].trigger) and "hour='8'" in str(jobs["digest"].trigger)
    assert "hour='3', minute='0'" in str(jobs["backup"].trigger)


# -- calendar, hygiene, health ------------------------------------------------------------------


async def test_calendar_feed(tmp_path: Path, upstream: Upstream) -> None:
    cfg = make_settings(tmp_path)
    await seeded(cfg)
    _, client = await make_client(cfg, upstream)
    async with client:
        assert (await client.get("/calendar/wrong.ics")).status_code == 404
        resp = await client.get("/calendar/cal-token-abc.ics")
    assert resp.status_code == 200 and resp.headers["cache-control"] == "no-store"
    assert resp.headers["content-type"].startswith("text/calendar")
    body = resp.text
    assert "SUMMARY:The Gate of the Feral Gods (Dungeon Crawler Carl #4)" in body
    assert "DTSTART;VALUE=DATE:20270301" in body and "Book Five" not in body  # TBA stays off the calendar
    assert all(len(line.encode()) <= 75 for line in body.split("\r\n"))


async def test_hygiene_dismiss_and_health(tmp_path: Path, upstream: Upstream) -> None:
    cfg = make_settings(tmp_path)
    await init_db(cfg.db_path)
    async with open_db(cfg.db_path) as conn:
        await conn.execute("INSERT INTO owned_items (abs_item_id, title, author_name) VALUES ('li1', 'Solo', 'A')")
        await conn.commit()
    _, client = await make_client(cfg, upstream)
    async with client:
        before = (await client.get("/api/hygiene")).json()
        assert (await client.post("/api/hygiene/li1/dismiss", headers=M2M)).status_code == 200
        assert (await client.post("/api/hygiene/nope/dismiss", headers=M2M)).status_code == 404
        after = (await client.get("/api/hygiene")).json()
        health = await client.get("/api/health")
    assert before["counts"] == {"missing_asin": 1, "missing_series": 1} and after["counts"] == {}
    assert before["issues"]["missing_asin"][0]["abs_link"] == "https://abs.example/item/li1"
    assert health.status_code == 200 and health.json()["database"]["ok"] is True


# -- review fixes -------------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("expr", "weekday"),
    [("0 8 * * 0", "Sun"), ("0 8 * * 7", "Sun"), ("0 8 * * SUN", "Sun"), ("0 8 * * 1", "Mon"), ("0 8 * * 6", "Sat")],
)
def test_digest_cron_uses_cron_weekday_numbers(expr: str, weekday: str) -> None:
    from zoneinfo import ZoneInfo

    from backend.settings_store import cron_trigger, validate_setting

    tz = ZoneInfo("America/Los_Angeles")
    fire = cron_trigger(expr, tz).get_next_fire_time(None, datetime(2026, 12, 14, tzinfo=tz))  # a Monday
    assert fire.strftime("%a") == weekday
    assert validate_setting("DIGEST_CRON", expr) == expr
    with pytest.raises(ValueError):
        validate_setting("DIGEST_CRON", "0 8 * * */2")


async def test_digest_is_not_sent_twice_and_can_run_again_in_the_same_minute(tmp_path: Path) -> None:
    cfg = make_settings(tmp_path, WEBHOOK_URL="https://ntfy.sh/topic")
    await seeded(cfg)
    async with open_db(cfg.db_path) as conn:
        await conn.execute("UPDATE notifications_log SET delivery_status = 'sent' WHERE delivery_status = 'queued'")
        await conn.commit()
    b1, b2 = await bid(cfg, "A2"), await bid(cfg, "A3")
    now = datetime(2026, 12, 19, 16, 0, tzinfo=timezone.utc)
    sent: list[str] = []

    async def sender(event_type: str, title: str, body: str) -> None:
        # While the digest is in flight, the 15-minute flush runs: it must not send it again.
        if event_type == "digest":
            async with open_db(cfg.db_path) as other:
                assert (await dispatcher.flush(other, cfg, now=now, sender=sender)).sent == 0
        sent.append(event_type)

    await _queue(cfg, "date_changed", book_id=b1, new_date="2027-01-02")
    async with open_db(cfg.db_path) as conn:
        assert (await dispatcher.run_digest(conn, cfg, now=now, sender=sender)).sent == 1
    await _queue(cfg, "date_changed", book_id=b2, new_date="2027-01-03")
    async with open_db(cfg.db_path) as conn:  # same minute: no duplicate-key failure
        assert (await dispatcher.run_digest(conn, cfg, now=now, sender=sender)).sent == 1
    assert sent == ["digest", "digest"]


async def test_flush_never_sends_items_waiting_in_a_digest(tmp_path: Path) -> None:
    cfg = make_settings(tmp_path, WEBHOOK_URL="https://ntfy.sh/topic")
    await seeded(cfg)
    async with open_db(cfg.db_path) as conn:
        await conn.execute("UPDATE notifications_log SET delivery_status = 'sent' WHERE delivery_status = 'queued'")
        await conn.commit()
    await _queue(cfg, "date_changed", book_id=await bid(cfg, "A2"), new_date="2027-01-02")
    now = datetime(2026, 12, 19, 16, 0, tzinfo=timezone.utc)

    async def broken(event_type: str, title: str, body: str) -> None:
        raise httpx.ConnectError("down")

    async with open_db(cfg.db_path) as conn:
        await dispatcher.run_digest(conn, cfg, now=now, sender=broken)  # the digest waits for a retry
    sent: list[str] = []

    async def sender(event_type: str, title: str, body: str) -> None:
        sent.append(event_type)

    instant = cfg.model_copy(update={"NOTIFY_MODE": "instant"})
    async with open_db(cfg.db_path) as conn:
        await dispatcher.flush(conn, instant, now=now.replace(hour=17), sender=sender)
    assert sent == ["digest"]  # the date change goes out once, inside its digest


def test_restart_does_not_rerun_a_recent_catalog_sync(tmp_path: Path) -> None:
    from datetime import timedelta
    from zoneinfo import ZoneInfo

    from backend.scheduler import JobRunner, build_scheduler

    cfg = make_settings(tmp_path)
    tz = ZoneInfo(cfg.TZ)
    last = datetime.now(timezone.utc) - timedelta(hours=1)
    scheduler = build_scheduler(cfg, JobRunner(cfg), {"catalog_sync": last})
    first = scheduler.get_job("catalog_sync").trigger.start_date
    assert abs((first - (last + timedelta(hours=24)).astimezone(tz)).total_seconds()) < 1
    fresh = build_scheduler(cfg, JobRunner(cfg)).get_job("catalog_sync").trigger.start_date
    assert fresh - datetime.now(tz) < timedelta(minutes=31)


async def test_backup_status_red_when_nightly_snapshots_stop(tmp_path: Path) -> None:
    from backend.jobs import backup_status, local_today

    cfg = make_settings(tmp_path)
    await init_db(cfg.db_path)
    cfg.backups_dir.mkdir(parents=True, exist_ok=True)
    async with open_db(cfg.db_path) as conn:
        await conn.execute("INSERT INTO backup_checks (snapshot_file, integrity_ok, row_counts_json, status) "
                           "VALUES ('x', 1, '{}', 'passed')")
        await conn.commit()
        (cfg.backups_dir / f"tracker-{local_today(cfg):%Y%m%d}.db").write_bytes(b"")
        assert (await backup_status(conn, cfg))["status"] == "ok"
        for snap in cfg.backups_dir.iterdir():
            snap.unlink()
        (cfg.backups_dir / "tracker-20200101.db").write_bytes(b"")
        stale = await backup_status(conn, cfg)
    assert stale["status"] == "red" and stale["snapshot_age_days"] > 2


async def test_unknown_key_ids_do_not_refetch_on_every_request(upstream: Upstream) -> None:
    from backend.auth import JWKSCache

    _, upstream.jwks = _rsa_jwks()
    fetches = 0

    def counting(request: httpx.Request) -> httpx.Response:
        nonlocal fetches
        fetches += 1
        return upstream(request)

    cache = JWKSCache(httpx.MockTransport(counting))
    assert await cache.key_for(TEAM, "k1") is not None
    for _ in range(5):
        with pytest.raises(jwt.InvalidKeyError):
            await cache.key_for(TEAM, "made-up")
    assert fetches == 1


async def test_setting_can_be_cleared_back_to_env(tmp_path: Path, upstream: Upstream) -> None:
    cfg = make_settings(tmp_path, WEBHOOK_URL="https://ntfy.sh/from-env")
    _, client = await make_client(cfg, upstream)
    async with client:
        assert (await client.put("/api/settings/WEBHOOK_URL", json={"value": ""}, headers=M2M)).status_code == 200
        meta = {m["key"]: m for m in (await client.get("/api/settings")).json()}
        assert meta["WEBHOOK_URL"]["source"] == "db" and meta["WEBHOOK_URL"]["configured"] is False
        assert (await client.delete("/api/settings/WEBHOOK_URL")).status_code == 401
        cleared = (await client.delete("/api/settings/WEBHOOK_URL", headers=M2M)).json()
        meta = {m["key"]: m for m in (await client.get("/api/settings")).json()}
    assert cleared["cleared"] is True
    assert meta["WEBHOOK_URL"]["source"] == "env" and meta["WEBHOOK_URL"]["configured"] is True


async def test_book_action_refused_when_the_book_changed_meanwhile(tmp_path: Path, upstream: Upstream) -> None:
    from backend.api import library
    from backend.auth import Actor

    cfg = make_settings(tmp_path)
    await seeded(cfg)
    book_id = await bid(cfg, "A2")
    async with open_db(cfg.db_path) as conn:
        cursor = await conn.execute("SELECT * FROM books WHERE id = ?", (book_id,))
        checked = dict(await cursor.fetchone())
        await cursor.close()
        await conn.execute("UPDATE books SET ownership_status = 'owned' WHERE id = ?", (book_id,))  # a sync
        await conn.commit()
        with pytest.raises(library.HTTPException) as exc:
            await library._set_book(conn, Actor("m2m", "m2m"), checked, {"ownership_status": "ignored"})
    assert exc.value.status_code == 409
    assert (await rows(cfg.db_path, "SELECT ownership_status FROM books WHERE id = ?", (book_id,)))[0][
        "ownership_status"] == "owned"


async def test_upstream_search_failure_is_a_502(tmp_path: Path) -> None:
    cfg = make_settings(tmp_path)
    await init_db(cfg.db_path)

    def down(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("down")

    app = create_app(cfg, start_scheduler=False, transport=httpx.MockTransport(down))
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://tracker") as client:
        resp = await client.get("/api/upstream/search", params={"q": "dungeon"})
    assert resp.status_code == 502


async def test_health_stays_ok_while_a_job_holds_the_write_lock(tmp_path: Path, upstream: Upstream) -> None:
    from backend.db import get_write_lock

    cfg = make_settings(tmp_path)
    _, client = await make_client(cfg, upstream)
    async with client:
        async with get_write_lock():  # a long catalog sync
            resp = await client.get("/api/health")
        async with open_db(cfg.db_path) as writer:  # another connection holds SQLite's write lock
            await writer.execute("BEGIN IMMEDIATE")
            locked = await client.get("/api/health")
            await writer.rollback()
    assert resp.status_code == 200 and resp.json()["database"]["busy"] is True
    assert locked.status_code == 200 and locked.json()["database"] == {"ok": True, "busy": True, "error": None}
