"""Family listening profiles: each member's ABS token, verified via ``/api/me`` and stored
encrypted as ``ABS_PROFILE_TOKEN_<profile_id>``; plus the per-profile "Up Next" view."""

from __future__ import annotations

import uuid
from typing import Any
from urllib.parse import urlsplit

import aiosqlite
import httpx
from fastapi import APIRouter, Depends, HTTPException, Request, status
from pydantic import BaseModel, Field

from backend.api.deps import base_settings, current_settings, fetch_all, fetch_one, get_conn, require_row
from backend.audit import audit
from backend.auth import Actor, require_actor
from backend.config import Settings
from backend.crypto import SettingsCryptoError, decrypt_secret
from backend.db import get_write_lock
from backend.login import require_admin
from backend.matcher import box_range_in_series
from backend.settings_store import save_setting

router = APIRouter()
# Settings and Hygiene: Audiobookshelf root/admin accounts only (Justin, December 20, 2026).
ADMIN_ONLY = Depends(require_admin)


async def abs_me(cfg: Settings, token: str, transport: httpx.AsyncBaseTransport | None = None) -> dict[str, Any]:
    """GET {ABS_URL}/api/me with ``token``. Raises ValueError when the token is not accepted."""
    if not cfg.ABS_URL or urlsplit(cfg.ABS_URL).scheme not in ("https", "http"):
        raise ValueError("ABS_URL is not configured")
    kwargs: dict[str, Any] = {"timeout": 15.0, "follow_redirects": False}
    if transport is not None:
        kwargs["transport"] = transport
    async with httpx.AsyncClient(**kwargs) as client:
        resp = await client.get(f"{cfg.ABS_URL}/api/me", headers={"Authorization": f"Bearer {token}"})
    if resp.status_code in (401, 403):
        raise ValueError("Audiobookshelf rejected the token")
    if resp.status_code != 200:
        raise ValueError(f"Audiobookshelf answered {resp.status_code}")
    data = resp.json()
    if not isinstance(data, dict) or not data.get("id"):
        raise ValueError("unexpected /api/me response")
    return data


class ProfileIn(BaseModel):
    display_name: str = Field(min_length=1, max_length=80)
    token: str = Field(min_length=8, max_length=4000)


@router.get("/api/profiles")
async def list_profiles(conn: aiosqlite.Connection = Depends(get_conn)) -> list[dict[str, Any]]:
    return await fetch_all(
        conn,
        """
        SELECT p.id, p.display_name, p.abs_user_id, p.is_default, p.active, p.created_at,
               s.key IS NOT NULL AS has_stored_token, s.last_verified_at
        FROM abs_profiles p LEFT JOIN app_settings s ON s.key = p.token_setting_key
        ORDER BY p.is_default DESC, p.display_name
        """,
    )


@router.post("/api/profiles", status_code=status.HTTP_201_CREATED, dependencies=[ADMIN_ONLY])
async def create_profile(
    body: ProfileIn, request: Request, actor: Actor = Depends(require_actor),
    conn: aiosqlite.Connection = Depends(get_conn),
) -> dict[str, Any]:
    cfg = await current_settings(request, conn)
    if not cfg.SETTINGS_ENCRYPTION_KEY:
        raise HTTPException(status.HTTP_503_SERVICE_UNAVAILABLE, "SETTINGS_ENCRYPTION_KEY is not configured")
    try:
        me = await abs_me(cfg, body.token, request.app.state.transport)
    except (ValueError, httpx.HTTPError) as exc:
        detail = str(exc) if isinstance(exc, ValueError) else type(exc).__name__
        raise HTTPException(status.HTTP_400_BAD_REQUEST, f"token test failed: {detail}") from exc
    if await fetch_one(conn, "SELECT 1 FROM abs_profiles WHERE abs_user_id = ?", (str(me["id"]),)):
        raise HTTPException(status.HTTP_409_CONFLICT, "that Audiobookshelf user already has a profile")
    profile_id = str(uuid.uuid4())
    key = f"ABS_PROFILE_TOKEN_{profile_id}"
    async with get_write_lock():
        await save_setting(conn, base_settings(request), key, body.token, verified=True)
        await conn.execute(
            "INSERT INTO abs_profiles (id, display_name, abs_user_id, token_setting_key, is_default, active) "
            "VALUES (?, ?, ?, ?, 0, 1)",
            (profile_id, body.display_name.strip(), str(me["id"]), key),
        )
        await audit(conn, actor, "profile", profile_id, "created", None, body.display_name.strip())
        await conn.commit()
    return {"id": profile_id, "display_name": body.display_name.strip(), "abs_user_id": str(me["id"]),
            "abs_username": me.get("username")}


@router.delete("/api/profiles/{profile_id}", dependencies=[ADMIN_ONLY])
async def delete_profile(
    profile_id: str, actor: Actor = Depends(require_actor), conn: aiosqlite.Connection = Depends(get_conn)
) -> dict[str, Any]:
    profile = await require_row(conn, "abs_profiles", profile_id)
    if profile["is_default"]:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "the default profile uses ABS_API_TOKEN and can't be removed")
    async with get_write_lock():
        await conn.execute("DELETE FROM abs_profiles WHERE id = ?", (profile_id,))
        await conn.execute("DELETE FROM app_settings WHERE key = ?", (profile["token_setting_key"],))
        await audit(conn, actor, "profile", profile_id, "deleted", profile["display_name"], None)
        await conn.commit()
    return {"id": profile_id, "deleted": True}


@router.post("/api/profiles/{profile_id}/test", dependencies=[ADMIN_ONLY])
async def test_profile(
    profile_id: str, request: Request, actor: Actor = Depends(require_actor),
    conn: aiosqlite.Connection = Depends(get_conn),
) -> dict[str, Any]:
    profile = await require_row(conn, "abs_profiles", profile_id)
    cfg = await current_settings(request, conn)
    stored = await fetch_one(conn, "SELECT encrypted_value FROM app_settings WHERE key = ?",
                             (profile["token_setting_key"],))
    try:
        if stored is not None:
            token = decrypt_secret(stored["encrypted_value"], cfg.SETTINGS_ENCRYPTION_KEY)
        elif profile["token_setting_key"] == "ABS_API_TOKEN" and cfg.ABS_API_TOKEN:
            token = cfg.ABS_API_TOKEN
        else:
            raise ValueError("no token stored for this profile")
        me = await abs_me(cfg, token, request.app.state.transport)
    except (ValueError, SettingsCryptoError, httpx.HTTPError) as exc:
        detail = str(exc) if isinstance(exc, ValueError) else type(exc).__name__
        return {"id": profile_id, "ok": False, "error": detail}
    async with get_write_lock():
        if stored is not None:
            await conn.execute("UPDATE app_settings SET last_verified_at = CURRENT_TIMESTAMP WHERE key = ?",
                               (profile["token_setting_key"],))
        if profile["abs_user_id"] is None:
            await conn.execute("UPDATE abs_profiles SET abs_user_id = ? WHERE id = ?", (str(me["id"]), profile_id))
        await conn.commit()
    return {"id": profile_id, "ok": True, "abs_username": me.get("username")}


@router.get("/api/up-next")
async def up_next(profile_id: str | None = None, limit: int = 20,
                  conn: aiosqlite.Connection = Depends(get_conn)) -> dict[str, Any]:
    """Active series for one profile (default profile when omitted): what to listen to next, or
    what to get next. A series is active when the profile listened to one of its books in the
    last 120 days."""
    if profile_id is None:
        row = await fetch_one(conn, "SELECT id FROM abs_profiles WHERE is_default = 1")
        if row is None:
            return {"profile_id": None, "series": []}
        profile_id = row["id"]
    else:
        await require_row(conn, "abs_profiles", profile_id)
    active = await fetch_all(
        conn,
        """
        SELECT bs.series_id, s.title AS series_title, a.name AS author_name,
               max(pp.last_listened_at) AS last_listened_at,
               max(CASE WHEN pp.is_finished = 1 OR pp.progress > 0
                        THEN bs.sequence_num END) AS reached
        FROM profile_progress pp
        JOIN books b ON b.abs_item_id = pp.abs_item_id
        JOIN book_series bs ON bs.book_id = b.id
        JOIN series s ON s.id = bs.series_id AND s.tracking_mode <> 'ignored'
        JOIN authors a ON a.id = s.author_id
        WHERE pp.profile_id = ?
          AND pp.last_listened_at >= (CAST(strftime('%s', 'now', '-120 days') AS INTEGER) * 1000)
        GROUP BY bs.series_id
        ORDER BY last_listened_at DESC
        LIMIT ?
        """,
        (profile_id, max(1, min(limit, 100))),
    )
    # A box set reaches as far as it goes in each series' own numbers.
    boxes = await fetch_all(
        conn,
        """
        SELECT b.title, b.omnibus_start, b.omnibus_end, bs.series_id, bs.sequence, bs.sequence_num, bs.is_primary
        FROM profile_progress pp JOIN books b ON b.abs_item_id = pp.abs_item_id AND b.is_omnibus = 1
        JOIN book_series bs ON bs.book_id = b.id
        WHERE pp.profile_id = ? AND (pp.is_finished = 1 OR pp.progress > 0)
          AND pp.last_listened_at >= (CAST(strftime('%s', 'now', '-120 days') AS INTEGER) * 1000)
        """,
        (profile_id,),
    )
    ends: dict[str, float] = {}
    for box in boxes:
        held = box_range_in_series(box)
        if held is not None:
            ends[box["series_id"]] = max(ends.get(box["series_id"], 0), held[1])
    out = []
    for series in active:
        if series["series_id"] in ends:
            series["reached"] = max(series["reached"] or 0, ends[series["series_id"]])
        current = await fetch_one(
            conn,
            """
            SELECT b.id, b.title, bs.sequence, pp.progress,
                   b.ownership_status IN ('owned', 'owned_via_omnibus') AS on_server FROM profile_progress pp
            JOIN books b ON b.abs_item_id = pp.abs_item_id
            JOIN book_series bs ON bs.book_id = b.id AND bs.series_id = ?
            WHERE pp.profile_id = ? AND pp.is_finished = 0 AND pp.progress > 0
            ORDER BY pp.last_listened_at DESC LIMIT 1
            """,
            (series["series_id"], profile_id),
        )
        nxt = await fetch_one(
            conn,
            """
            SELECT b.id, b.title, bs.sequence, bs.sequence_num, b.ownership_status, b.release_status, b.release_date,
                   b.covered_by_edition, b.abs_item_id IS NOT NULL AS on_server
            FROM book_series bs JOIN books b ON b.id = bs.book_id
            LEFT JOIN profile_progress pp ON pp.abs_item_id = b.abs_item_id AND pp.profile_id = ?
            WHERE bs.series_id = ? AND bs.sequence_num > COALESCE(?, 0)
              AND b.is_omnibus = 0 AND b.match_confidence <> 'needs_review'
              AND b.ownership_status <> 'ignored' AND COALESCE(pp.is_finished, 0) = 0
              AND (bs.sequence_num = CAST(bs.sequence_num AS INTEGER))
            ORDER BY bs.sequence_num LIMIT 1
            """,
            (profile_id, series["series_id"], series["reached"]),
        )
        if nxt is not None:
            owned = nxt["ownership_status"] in ("owned", "owned_via_omnibus") or bool(nxt["covered_by_edition"])
            nxt["action"] = "listen" if owned else ("get" if nxt["release_status"] == "released" else "wait")
        out.append({**series, "listening": current, "next": nxt})
    return {"profile_id": profile_id, "series": out}
