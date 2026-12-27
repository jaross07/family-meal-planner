"""Sign-in with an Audiobookshelf account (Phase 1.5, December 20, 2026).

The sign-in page posts a username and password to ``POST /api/auth/login``. The tracker passes
them to the ABS server's own ``POST /login``; when ABS accepts them, the tracker revokes the ABS
session it just made, starts its own session (an HttpOnly cookie; only a SHA-256 of it is stored
in ``login_sessions``) and never keeps the password or any ABS token.

* Every ``/api`` route needs a session, except ``/api/auth/*`` and ``/api/health`` (the Docker
  healthcheck). The machine-to-machine write secret also works, for scripts and local dev. The
  calendar feed (``/calendar``) keeps its own token.
* The tracked list is shared: any signed-in user may change it. Hygiene and Settings are for ABS
  ``root`` and ``admin`` accounts only (Justin, December 20, 2026): :func:`require_admin`.
* Once an hour a session's user is looked up in ABS with the server token; a user who was deleted,
  disabled or demoted in ABS loses the session or the admin role. If ABS can't be reached the
  session carries on.
* ``LOGIN_REQUIRED=false`` turns all of this off (the Session 4 behaviour: Cloudflare Access only).
"""

from __future__ import annotations

import hashlib
import hmac
import logging
import secrets
import time
from collections import deque
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Any

import aiosqlite
import httpx
from fastapi import APIRouter, HTTPException, Request, Response, status
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field

from backend.config import Settings
from backend.db import get_write_lock, open_db
from backend.settings_store import effective_settings

logger = logging.getLogger(__name__)

COOKIE_NAME = "tracker_session"
ADMIN_TYPES = frozenset({"root", "admin"})
RECHECK_SECONDS = 3600
ABS_TIMEOUT_SECONDS = 15.0
SIGN_IN_REQUIRED = "sign_in_required"  # the 401 detail the UI watches for
OPEN_PATHS = ("/api/auth/", "/api/health")

# Failed sign-ins: every attempt reaches ABS from the VM's one address, and ABS locks that address
# out after 40 failures in 10 minutes. Stop well before that, per client and per username.
FAIL_WINDOW_SECONDS = 15 * 60
FAIL_LIMIT = 5
FAIL_LIMIT_TOTAL = 20


@dataclass(frozen=True)
class SessionUser:
    abs_user_id: str
    username: str
    user_type: str

    @property
    def is_admin(self) -> bool:
        return self.user_type in ADMIN_TYPES


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _fmt(dt: datetime) -> str:
    return dt.strftime("%Y-%m-%d %H:%M:%S")


def _hash(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


def _client_ip(request: Request) -> str:
    # cloudflared passes the visitor's address in CF-Connecting-IP; everyone else is the tunnel.
    return request.headers.get("cf-connecting-ip") or (request.client.host if request.client else "?")


class FailedLogins:
    """Recent failed sign-ins in memory (one process, see backend/main.py)."""

    def __init__(self) -> None:
        self._fails: dict[str, deque[float]] = {}

    def _recent(self, key: str) -> deque[float]:
        q = self._fails.setdefault(key, deque())
        cutoff = time.monotonic() - FAIL_WINDOW_SECONDS
        while q and q[0] < cutoff:
            q.popleft()
        return q

    def blocked(self, ip: str, username: str) -> bool:
        return (len(self._recent(f"ip:{ip}")) >= FAIL_LIMIT or len(self._recent(f"user:{username}")) >= FAIL_LIMIT
                or len(self._recent("all")) >= FAIL_LIMIT_TOTAL)

    def record(self, ip: str, username: str) -> None:
        now = time.monotonic()
        for key in (f"ip:{ip}", f"user:{username}", "all"):
            self._recent(key).append(now)

    def clear(self, ip: str, username: str) -> None:
        self._fails.pop(f"ip:{ip}", None)
        self._fails.pop(f"user:{username}", None)


def _client(request: Request) -> httpx.AsyncClient:
    kwargs: dict[str, Any] = {"timeout": ABS_TIMEOUT_SECONDS}
    if request.app.state.transport is not None:
        kwargs["transport"] = request.app.state.transport
    return httpx.AsyncClient(**kwargs)


async def _abs_login(request: Request, abs_url: str, username: str, password: str) -> dict[str, Any]:
    """Check the credentials with ABS and return its user object, or raise HTTPException."""
    async with _client(request) as client:
        try:
            resp = await client.post(f"{abs_url}/login", json={"username": username, "password": password},
                                     headers={"x-return-tokens": "true"})
        except httpx.HTTPError as exc:
            logger.warning("ABS sign-in check failed: %s", type(exc).__name__)
            raise HTTPException(status.HTTP_502_BAD_GATEWAY, "Can't reach Audiobookshelf. Try again shortly.") from exc
        if resp.status_code == 401:
            raise HTTPException(status.HTTP_401_UNAUTHORIZED, "Wrong username or password.")
        if resp.status_code == 429:
            raise HTTPException(status.HTTP_429_TOO_MANY_REQUESTS,
                                "Audiobookshelf has paused sign-ins after too many tries. Wait a few minutes.")
        if resp.status_code != 200:
            raise HTTPException(status.HTTP_502_BAD_GATEWAY, f"Audiobookshelf answered {resp.status_code}.")
        try:
            user = resp.json()["user"]
            assert isinstance(user, dict) and user.get("id")
        except (ValueError, KeyError, TypeError, AssertionError) as exc:
            raise HTTPException(status.HTTP_502_BAD_GATEWAY, "Unexpected answer from Audiobookshelf.") from exc
        # The tracker keeps its own session, so end the one ABS just made (ABS 2.26+ returns a
        # refresh token with x-return-tokens; older servers have nothing to end).
        refresh = user.get("refreshToken")
        if refresh:
            try:
                await client.post(f"{abs_url}/logout", headers={"x-refresh-token": str(refresh)})
            except httpx.HTTPError:
                logger.info("could not end the ABS session made by a tracker sign-in")
    return user


def _allowed(cfg: Settings, user: dict[str, Any]) -> bool:
    if user.get("isActive") is False:
        return False
    if str(user.get("type") or "").lower() not in cfg.login_allowed_types:
        return False
    allowed_users = cfg.login_allowed_users
    return not allowed_users or str(user.get("username") or "").lower() in allowed_users


def _cookie_secure(request: Request) -> bool:
    # Behind Cloudflare the browser always uses https; only plain local development has http.
    return (request.url.hostname or "") not in ("localhost", "127.0.0.1")


async def _recheck(request: Request, conn: aiosqlite.Connection, token_hash: str, user: SessionUser) -> SessionUser | None:
    """Ask ABS (with the server token) whether the user still exists, is active and allowed.
    Returns the refreshed user, None when the session must end, or the same user if ABS can't say."""
    if get_write_lock().locked():
        return user  # a sync is writing; never make a page wait for it, check on a later request
    cfg = await effective_settings(conn, request.app.state.settings)
    if not (cfg.ABS_URL and cfg.ABS_API_TOKEN):
        return user
    try:
        async with _client(request) as client:
            resp = await client.get(f"{cfg.ABS_URL}/api/users/{user.abs_user_id}",
                                    headers={"Authorization": f"Bearer {cfg.ABS_API_TOKEN}"})
    except httpx.HTTPError:
        return user
    if resp.status_code == 404:
        fresh: SessionUser | None = None
    elif resp.status_code != 200:
        return user  # e.g. the server token is not an admin's: can't tell, keep going
    else:
        try:
            data = resp.json()
        except ValueError:
            return user
        fresh = (SessionUser(user.abs_user_id, str(data.get("username") or user.username),
                             str(data.get("type") or "").lower())
                 if _allowed(cfg, data) else None)
    async with get_write_lock():
        if fresh is None:
            await conn.execute("DELETE FROM login_sessions WHERE token_hash = ?", (token_hash,))
        else:
            await conn.execute(
                "UPDATE login_sessions SET username = ?, user_type = ?, checked_at = ? WHERE token_hash = ?",
                (fresh.username, fresh.user_type, _fmt(_now()), token_hash))
        await conn.commit()
    return fresh


async def session_user(request: Request) -> SessionUser | None:
    token = request.cookies.get(COOKIE_NAME)
    if not token:
        return None
    token_hash = _hash(token)
    async with open_db(request.app.state.settings.db_path) as conn:
        cursor = await conn.execute(
            "SELECT abs_user_id, username, user_type, checked_at FROM login_sessions "
            "WHERE token_hash = ? AND expires_at > ?", (token_hash, _fmt(_now())))
        row = await cursor.fetchone()
        await cursor.close()
        if row is None:
            return None
        user = SessionUser(row["abs_user_id"], row["username"], row["user_type"])
        checked = datetime.strptime(row["checked_at"], "%Y-%m-%d %H:%M:%S").replace(tzinfo=timezone.utc)
        if (_now() - checked).total_seconds() > RECHECK_SECONDS:
            return await _recheck(request, conn, token_hash, user)
        return user


def _has_write_secret(request: Request) -> bool:
    secret = request.headers.get("X-Api-Write-Secret")
    expected = request.app.state.settings.API_WRITE_SECRET
    return bool(secret and expected and hmac.compare_digest(secret.encode(), expected.encode()))


async def login_middleware(request: Request, call_next: Any) -> Any:
    """Every /api route needs a signed-in user (or the write secret) when LOGIN_REQUIRED is on."""
    request.state.user = None
    cfg: Settings = request.app.state.settings
    path = request.url.path
    if not cfg.LOGIN_REQUIRED or not path.startswith("/api/") or path.startswith(OPEN_PATHS):
        if cfg.LOGIN_REQUIRED and path.startswith("/api/auth/"):
            request.state.user = await session_user(request)
        return await call_next(request)
    if _has_write_secret(request):
        # Scripts need no sign-in. A signed-in browser behind the local dev proxy (which adds the
        # secret) still acts as its ABS user, so marks and the audit name the person.
        request.state.user = await session_user(request)
        return await call_next(request)
    user = await session_user(request)
    if user is None:
        return JSONResponse({"detail": SIGN_IN_REQUIRED}, status_code=status.HTTP_401_UNAUTHORIZED)
    request.state.user = user
    return await call_next(request)


def is_admin(request: Request) -> bool:
    """ABS root/admin. Scripts with the write secret, and the app with sign-in turned off, count too."""
    user: SessionUser | None = getattr(request.state, "user", None)
    return user is None or user.is_admin


async def require_admin(request: Request) -> None:
    """Hygiene and Settings: ABS root/admin only."""
    if not is_admin(request):
        raise HTTPException(status.HTTP_403_FORBIDDEN, "Only Audiobookshelf admins can open this.")


# -- routes ---------------------------------------------------------------------------------------

router = APIRouter()


class LoginBody(BaseModel):
    username: str = Field(min_length=1, max_length=200)
    password: str = Field(max_length=1000)


async def _me(request: Request, user: SessionUser) -> dict[str, Any]:
    async with open_db(request.app.state.settings.db_path) as conn:
        cursor = await conn.execute(
            "SELECT id FROM abs_profiles WHERE abs_user_id = ? AND active = 1", (user.abs_user_id,))
        row = await cursor.fetchone()
        await cursor.close()
    return {"login_required": True, "username": user.username, "is_admin": user.is_admin,
            "profile_id": row["id"] if row else None}


@router.get("/api/auth/me")
async def me(request: Request) -> dict[str, Any]:
    cfg: Settings = request.app.state.settings
    if not cfg.LOGIN_REQUIRED:
        return {"login_required": False, "username": None, "is_admin": True, "profile_id": None}
    user: SessionUser | None = request.state.user
    if user is None:
        raise HTTPException(status.HTTP_401_UNAUTHORIZED, SIGN_IN_REQUIRED)
    return await _me(request, user)


@router.post("/api/auth/login")
async def login(body: LoginBody, request: Request, response: Response) -> dict[str, Any]:
    cfg: Settings = request.app.state.settings
    if request.headers.get("sec-fetch-site") in ("cross-site", "same-site"):
        raise HTTPException(status.HTTP_403_FORBIDDEN, "sign in from the tracker's own page")
    if not cfg.LOGIN_REQUIRED:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "sign-in is turned off")
    username = body.username.strip().lower()
    ip = _client_ip(request)
    fails: FailedLogins = request.app.state.failed_logins
    if fails.blocked(ip, username):
        raise HTTPException(status.HTTP_429_TOO_MANY_REQUESTS, "Too many tries. Wait 15 minutes and try again.")
    async with open_db(cfg.db_path) as conn:
        eff = await effective_settings(conn, cfg)
    if not eff.ABS_URL:
        raise HTTPException(status.HTTP_503_SERVICE_UNAVAILABLE, "Audiobookshelf is not configured.")
    try:
        abs_user = await _abs_login(request, eff.ABS_URL, body.username.strip(), body.password)
    except HTTPException as exc:
        if exc.status_code == status.HTTP_401_UNAUTHORIZED:
            fails.record(ip, username)
            logger.info("failed tracker sign-in for %r", username)
        raise
    if not _allowed(eff, abs_user):
        fails.record(ip, username)
        raise HTTPException(status.HTTP_403_FORBIDDEN, "This Audiobookshelf account can't use the tracker.")
    fails.clear(ip, username)

    user = SessionUser(str(abs_user["id"]), str(abs_user.get("username") or body.username),
                       str(abs_user.get("type") or "").lower())
    token = secrets.token_urlsafe(32)
    now = _now()
    expires = now + timedelta(days=cfg.LOGIN_SESSION_DAYS)
    async with open_db(cfg.db_path) as conn, get_write_lock():
        await conn.execute("DELETE FROM login_sessions WHERE expires_at <= ?", (_fmt(now),))
        await conn.execute(
            "INSERT INTO login_sessions (token_hash, abs_user_id, username, user_type, expires_at, checked_at) "
            "VALUES (?, ?, ?, ?, ?, ?)",
            (_hash(token), user.abs_user_id, user.username, user.user_type, _fmt(expires), _fmt(now)))
        await conn.commit()
    response.set_cookie(COOKIE_NAME, token, max_age=cfg.LOGIN_SESSION_DAYS * 86400, httponly=True,
                        secure=_cookie_secure(request), samesite="lax", path="/")
    logger.info("tracker sign-in: %s (%s)", user.username, user.user_type)
    return await _me(request, user)


@router.post("/api/auth/logout")
async def logout(request: Request, response: Response) -> dict[str, Any]:
    token = request.cookies.get(COOKIE_NAME)
    if token:
        async with open_db(request.app.state.settings.db_path) as conn, get_write_lock():
            await conn.execute("DELETE FROM login_sessions WHERE token_hash = ?", (_hash(token),))
            await conn.commit()
    response.delete_cookie(COOKIE_NAME, path="/", secure=_cookie_secure(request), httponly=True, samesite="lax")
    return {"signed_out": True}

