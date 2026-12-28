"""Sign-in with an Audiobookshelf account (backend/login.py, Phase 1.5)."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import httpx

from backend.db import open_db
from backend.db import init_db
from backend.main import create_app
from tests.test_session4 import M2M, Upstream, make_settings, seeded

PASSWORDS = {"justin": ("pw-justin", {"id": "usr-admin", "username": "Justin", "type": "root", "isActive": True}),
             "kid": ("pw-kid", {"id": "usr-kid", "username": "Kid", "type": "user", "isActive": True}),
             "visitor": ("pw-guest", {"id": "usr-guest", "username": "visitor", "type": "guest", "isActive": True})}


class ABSLogin(Upstream):
    """Upstream mock plus ABS's /login, /logout and /api/users/:id."""

    def __init__(self) -> None:
        super().__init__()
        self.logins: list[dict[str, Any]] = []
        self.logouts: list[str] = []
        self.user_lookup: dict[str, httpx.Response] = {}

    def __call__(self, request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if path == "/login":
            data = json.loads(request.content)
            self.logins.append({"username": data["username"], "tokens": request.headers.get("x-return-tokens")})
            entry = PASSWORDS.get(data["username"].lower())
            if entry is None or entry[0] != data["password"]:
                return httpx.Response(401, text="Unauthorized")
            return httpx.Response(200, json={"user": {**entry[1], "accessToken": "acc", "refreshToken": "ref-123"}})
        if path == "/logout":
            self.logouts.append(request.headers.get("x-refresh-token", ""))
            return httpx.Response(200, json={})
        if path.startswith("/api/users/"):
            uid = path.rsplit("/", 1)[1]
            if uid in self.user_lookup:
                return self.user_lookup[uid]
            for _pw, user in PASSWORDS.values():
                if user["id"] == uid:
                    return httpx.Response(200, json=user)
            return httpx.Response(404)
        return super().__call__(request)


async def make_client(cfg: Any, upstream: Upstream) -> tuple[Any, httpx.AsyncClient]:
    """Like test_session4's, over https: the session cookie is Secure (Cloudflare serves https)."""
    await init_db(cfg.db_path)
    app = create_app(cfg, start_scheduler=False, transport=httpx.MockTransport(upstream))
    return app, httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="https://tracker")


async def sign_in(client: httpx.AsyncClient, username: str, password: str) -> httpx.Response:
    return await client.post("/api/auth/login", json={"username": username, "password": password})


async def test_everything_but_health_needs_sign_in(tmp_path: Path) -> None:
    cfg = make_settings(tmp_path, LOGIN_REQUIRED=True)
    await seeded(cfg)
    _, client = await make_client(cfg, ABSLogin())
    async with client:
        resp = await client.get("/api/books/missing")
        assert resp.status_code == 401 and resp.json()["detail"] == "sign_in_required"
        assert (await client.get("/api/auth/me")).status_code == 401
        assert (await client.get("/api/health")).status_code == 200
        assert (await client.get("/calendar/cal-token-abc.ics")).status_code == 200
        # Scripts keep working with the write secret.
        assert (await client.get("/api/books/missing", headers=M2M)).status_code == 200


async def test_sign_in_with_abs_account(tmp_path: Path) -> None:
    cfg = make_settings(tmp_path, LOGIN_REQUIRED=True)
    ids = await seeded(cfg)
    upstream = ABSLogin()
    _, client = await make_client(cfg, upstream)
    async with open_db(cfg.db_path) as conn:
        await conn.execute("INSERT INTO abs_profiles (id, display_name, abs_user_id, token_setting_key, is_default) "
                           "VALUES ('p-justin', 'Justin', 'usr-admin', 'ABS_API_TOKEN', 1)")
        await conn.commit()
    async with client:
        assert (await sign_in(client, "Justin", "nope")).status_code == 401
        resp = await sign_in(client, "Justin", "pw-justin")
        assert resp.status_code == 200
        assert resp.json() == {"login_required": True, "username": "Justin", "is_admin": True, "profile_id": "p-justin"}
        cookie = resp.headers["set-cookie"].lower()
        assert "tracker_session=" in cookie and "httponly" in cookie and "samesite=lax" in cookie
        assert "secure" in cookie  # not localhost
        # The ABS session made by the check is ended, and the password is never stored.
        assert upstream.logouts == ["ref-123"] and upstream.logins[-1]["tokens"] == "true"
        async with open_db(cfg.db_path) as conn:
            cur = await conn.execute("SELECT * FROM login_sessions")
            stored = [dict(r) for r in await cur.fetchall()]
        assert len(stored) == 1 and "pw-justin" not in str(stored)
        assert stored[0]["token_hash"] != client.cookies["tracker_session"]

        assert (await client.get("/api/books/missing")).status_code == 200
        assert (await client.get("/api/auth/me")).json()["username"] == "Justin"
        body = {"ids": [ids["series"]], "changes": {"include_novellas": False}}
        assert (await client.put("/api/series/bulk", json=body)).status_code == 200
        audit = (await client.get("/api/audit")).json()
        assert audit and audit[0]["actor"] == "Justin"

        assert (await client.post("/api/auth/logout")).status_code == 200
        client.cookies.set("tracker_session", stored[0]["token_hash"])  # a stolen hash is no cookie
        assert (await client.get("/api/books/missing")).status_code == 401


async def test_regular_users_share_the_list_but_not_settings_or_hygiene(tmp_path: Path) -> None:
    cfg = make_settings(tmp_path, LOGIN_REQUIRED=True)
    ids = await seeded(cfg)
    _, client = await make_client(cfg, ABSLogin())
    async with client:
        resp = await sign_in(client, "kid", "pw-kid")
        assert resp.json()["is_admin"] is False
        body = {"ids": [ids["series"]], "changes": {"include_novellas": False}}
        assert (await client.put("/api/series/bulk", json=body)).status_code == 200
        assert (await client.get("/api/profiles")).status_code == 200  # the profile switcher
        for method, path in (("GET", "/api/settings"), ("GET", "/api/hygiene"), ("GET", "/api/audit"),
                             ("GET", "/api/notifications"), ("POST", "/api/profiles"),
                             ("POST", "/api/sync/trigger"), ("GET", "/api/export/overrides")):
            resp = await client.request(method, path, json={} if method == "POST" else None)
            assert resp.status_code == 403, path


async def test_only_admins_see_why_a_job_failed(tmp_path: Path) -> None:
    cfg = make_settings(tmp_path, LOGIN_REQUIRED=True)
    await seeded(cfg)
    async with open_db(cfg.db_path) as conn:
        await conn.executemany(
            "INSERT INTO sync_runs (id, job_type, started_at, finished_at, status, error_summary) VALUES (?, ?, ?, ?, ?, ?)",
            [("a", "catalog_sync", "2099-01-01 10:00:00", "2099-01-01 14:00:00", "failed", "Stopped"),
             ("b", "abs_sync", "2099-01-01 10:00:00", "2099-01-01 10:01:00", "success", "one bad item")])
        await conn.commit()
    _, client = await make_client(cfg, ABSLogin())
    async with client:
        seen = {}
        for name, password in (("kid", "pw-kid"), ("Justin", "pw-justin")):
            assert (await sign_in(client, name, password)).status_code == 200
            runs = (await client.get("/api/dashboard/stats")).json()["last_runs"]
            seen[name] = {r["job_type"]: (r["status"], r.get("error", "hidden")) for r in runs}
    assert seen["kid"]["catalog_sync"] == ("failed", "hidden")
    assert seen["Justin"] == {**seen["Justin"], "catalog_sync": ("failed", "Stopped"), "abs_sync": ("success", None)}


async def test_guests_and_unlisted_users_are_refused(tmp_path: Path) -> None:
    cfg = make_settings(tmp_path, LOGIN_REQUIRED=True, LOGIN_ALLOWED_USERS="justin")
    _, client = await make_client(cfg, ABSLogin())
    async with client:
        assert (await sign_in(client, "visitor", "pw-guest")).status_code == 403
        assert (await sign_in(client, "kid", "pw-kid")).status_code == 403
        assert (await sign_in(client, "justin", "pw-justin")).status_code == 200


async def test_repeated_failures_are_slowed_down_before_abs_locks_the_vm_out(tmp_path: Path) -> None:
    cfg = make_settings(tmp_path, LOGIN_REQUIRED=True)
    upstream = ABSLogin()
    _, client = await make_client(cfg, upstream)
    async with client:
        for _ in range(5):
            assert (await sign_in(client, "justin", "wrong")).status_code == 401
        assert (await sign_in(client, "justin", "pw-justin")).status_code == 429
        assert len(upstream.logins) == 5  # the blocked try never reached ABS


async def test_cross_site_sign_in_is_refused(tmp_path: Path) -> None:
    cfg = make_settings(tmp_path, LOGIN_REQUIRED=True)
    _, client = await make_client(cfg, ABSLogin())
    async with client:
        resp = await client.post("/api/auth/login", json={"username": "justin", "password": "pw-justin"},
                                 headers={"Sec-Fetch-Site": "cross-site"})
        assert resp.status_code == 403


async def test_session_ends_when_abs_disables_the_user_and_follows_a_demotion(tmp_path: Path) -> None:
    cfg = make_settings(tmp_path, LOGIN_REQUIRED=True)
    upstream = ABSLogin()
    _, client = await make_client(cfg, upstream)

    async def age_sessions() -> None:
        async with open_db(cfg.db_path) as conn:
            await conn.execute("UPDATE login_sessions SET checked_at = datetime('now', '-2 hours')")
            await conn.commit()

    async with client:
        await sign_in(client, "justin", "pw-justin")
        await age_sessions()
        upstream.user_lookup["usr-admin"] = httpx.Response(
            200, json={"id": "usr-admin", "username": "Justin", "type": "user", "isActive": True})
        assert (await client.get("/api/auth/me")).json()["is_admin"] is False
        assert (await client.get("/api/settings")).status_code == 403

        # ABS can't be reached: the session carries on.
        await age_sessions()
        upstream.user_lookup["usr-admin"] = httpx.Response(503)
        assert (await client.get("/api/books/missing")).status_code == 200

        await age_sessions()
        upstream.user_lookup["usr-admin"] = httpx.Response(
            200, json={"id": "usr-admin", "username": "Justin", "type": "root", "isActive": False})
        assert (await client.get("/api/books/missing")).status_code == 401


async def test_sign_in_can_be_turned_off(tmp_path: Path) -> None:
    cfg = make_settings(tmp_path, LOGIN_REQUIRED=False)
    _, client = await make_client(cfg, ABSLogin())
    async with client:
        assert (await client.get("/api/books/missing")).status_code == 200
        assert (await client.get("/api/auth/me")).json() == {
            "login_required": False, "username": None, "is_admin": True, "profile_id": None}
