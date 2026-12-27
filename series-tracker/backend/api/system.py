"""Health, settings, jobs, notifications, audit, hygiene, backups, export and the calendar feed."""

from __future__ import annotations

import hmac
import json
import sqlite3
from datetime import datetime, timezone
from typing import Any, Literal
from zoneinfo import ZoneInfo

import aiosqlite
import httpx
from fastapi import APIRouter, Depends, HTTPException, Query, Request, Response, status
from pydantic import BaseModel, Field

from backend import dispatcher
from backend.api.deps import base_settings, current_settings, fetch_all, fetch_one, get_conn, page
from backend.audit import audit
from backend.auth import Actor, require_actor
from backend.calendar_ics import build_calendar
from backend.config import Settings
from backend.db import get_write_lock
from backend.jobs import JOBS, backup_status
from backend.login import is_admin, require_admin
from backend.mam import MamUnavailable, mam_health, test_cookie
from backend.providers.base import ProviderError
from backend.providers.mam import MamProvider
from backend.vm_backup_status import vm_backup_status
from backend.settings_store import (
    SETTING_KEYS,
    clear_setting,
    save_setting,
    settings_metadata,
    validate_setting,
)

router = APIRouter()
# Settings and Hygiene: Audiobookshelf root/admin accounts only (Justin, December 20, 2026).
ADMIN_ONLY = Depends(require_admin)

TRIGGERABLE = tuple(name for name in JOBS if name != "flush") + ("flush",)


# -- health -------------------------------------------------------------------------------------


@router.get("/api/health")
async def health(request: Request, response: Response, conn: aiosqlite.Connection = Depends(get_conn)) -> dict[str, Any]:
    db_ok, db_error, db_busy = True, None, False
    try:
        await conn.execute("SELECT count(*) FROM schema_migrations")
        if get_write_lock().locked():
            # A job is writing (a catalog sync can hold the lock for minutes), which itself proves
            # the database is writable. Never wait for it: the healthcheck must answer quickly.
            db_busy = True
        else:
            await conn.execute("PRAGMA busy_timeout=2000")
            try:
                await conn.execute("BEGIN IMMEDIATE")  # proves the database is writable
                await conn.rollback()
            except sqlite3.OperationalError as exc:
                if "locked" not in str(exc) and "busy" not in str(exc):
                    raise
                db_busy = True  # another writer holds SQLite's lock: busy, not broken
    except Exception as exc:  # reported, not raised: this is the Docker healthcheck
        db_ok, db_error = False, type(exc).__name__
    scheduler = getattr(request.app.state, "scheduler", None)
    scheduler_ok = scheduler is not None and scheduler.running
    expect_scheduler = request.app.state.scheduler_enabled
    ok = db_ok and (scheduler_ok or not expect_scheduler)
    if not ok:
        response.status_code = status.HTTP_503_SERVICE_UNAVAILABLE
    runner = request.app.state.runner
    return {
        "status": "ok" if ok else "unhealthy",
        "database": {"ok": db_ok, "busy": db_busy, "error": db_error},
        "scheduler": {"running": scheduler_ok, "enabled": expect_scheduler},
        "jobs": {"running": sorted(runner.running), "last": runner.last},
    }


@router.get("/api/providers/health")
async def providers_health(request: Request, conn: aiosqlite.Connection = Depends(get_conn)) -> dict[str, Any]:
    providers = await fetch_all(conn, "SELECT * FROM provider_health ORDER BY provider_name")
    cfg = base_settings(request)
    # MyAnonamouse is for admins, and its last status means nothing once it is turned off.
    current = await current_settings(request, conn)
    if not is_admin(request) or not current.mam_configured:
        providers = [p for p in providers if p["provider_name"] != MamProvider.name]
    elif (mam := await mam_health(conn, current)) is not None:
        # From the last answer rather than the last health run, so a shutoff shows at once.
        row = next((p for p in providers if p["provider_name"] == mam.provider_name), None)
        if row is None:
            providers.append(row := {"provider_name": mam.provider_name, "schema_valid": 1, "last_checked_at": None,
                                     "last_healthy_at": None})
        row.update(status=mam.status, http_status=mam.http_status, error_message=mam.error_message)
    return {"providers": providers, "backup": await backup_status(conn, cfg),
            "vm_backup": vm_backup_status(cfg.VM_BACKUP_STATUS_DIR)}


@router.get("/api/vm-backups/status")
async def vm_backups(request: Request) -> dict[str, Any]:
    """The VM's nightly backup and Sunday restore drill, from their status files."""
    return vm_backup_status(base_settings(request).VM_BACKUP_STATUS_DIR)


@router.get("/api/backups/status")
async def backups(request: Request, conn: aiosqlite.Connection = Depends(get_conn)) -> dict[str, Any]:
    checks = await fetch_all(conn, "SELECT * FROM backup_checks ORDER BY id DESC LIMIT 10")
    for check in checks:
        check["row_counts"] = json.loads(check.pop("row_counts_json") or "{}")
    return {**await backup_status(conn, base_settings(request)), "recent_checks": checks}


# -- settings -----------------------------------------------------------------------------------


class SettingIn(BaseModel):
    value: str = Field(max_length=4000)
    test: bool = False


async def _test_setting(request: Request, conn: aiosqlite.Connection, cfg: Settings, key: str, value: str) -> str:
    """Prove a credential works before it is saved, and return the value to save. Raises
    HTTPException(400) on failure."""
    transport = request.app.state.transport
    trial = cfg.model_copy(update={key: value})
    try:
        if key == "ABS_API_TOKEN":
            from backend.api.profiles import abs_me

            await abs_me(trial, value, transport)
        elif key in ("HARDCOVER_API_KEY", "GOOGLE_BOOKS_API_KEY", "ABS_COMMUNITY_AUTH"):
            from backend.providers import build_providers

            name = {"HARDCOVER_API_KEY": "hardcover", "GOOGLE_BOOKS_API_KEY": "google_books",
                    "ABS_COMMUNITY_AUTH": "abs_community"}[key]
            providers = build_providers(trial, transport=transport)
            try:
                result = await providers[name].health_check()
            finally:
                for provider in providers.values():
                    await provider.aclose()
            if not result.is_healthy:
                raise ValueError(f"{name} probe: {result.status}")
        elif key in ("PROWLARR_API_KEY", "SABNZBD_API_KEY"):
            from backend.health import download_providers

            name = "prowlarr" if key == "PROWLARR_API_KEY" else "sabnzbd"
            provider = download_providers(trial, transport=transport).get(name)
            if provider is None:
                raise ValueError(f"set {'PROWLARR_URL' if name == 'prowlarr' else 'SABNZBD_URL'} in .env first")
            try:
                result = await provider.health_check()
            finally:
                await provider.aclose()
            if not result.is_healthy:
                raise ValueError(f"{name} probe: {result.status}: {result.error_message or ''}".rstrip(": "))
        elif key == "MAM_ID":
            value = await test_cookie(conn, base_settings(request), value, transport)
        elif key == "WEBHOOK_URL":
            if value:
                await dispatcher.make_sender(value, transport)("test", "Series tracker", "Test notification")
    except HTTPException:
        raise
    except (ValueError, ProviderError, MamUnavailable, httpx.HTTPError) as exc:
        detail = type(exc).__name__ if isinstance(exc, httpx.HTTPError) else str(exc)
        raise HTTPException(status.HTTP_400_BAD_REQUEST, f"{key} test failed: {detail}") from exc
    return value


@router.get("/api/settings", dependencies=[ADMIN_ONLY])
async def get_settings_meta(request: Request, conn: aiosqlite.Connection = Depends(get_conn)) -> list[dict[str, Any]]:
    return await settings_metadata(conn, base_settings(request))


@router.put("/api/settings/{key}", dependencies=[ADMIN_ONLY])
async def put_setting(
    key: str,
    body: SettingIn,
    request: Request,
    actor: Actor = Depends(require_actor),
    conn: aiosqlite.Connection = Depends(get_conn),
) -> dict[str, Any]:
    if key not in SETTING_KEYS:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "unknown setting")
    cfg = base_settings(request)
    if not cfg.SETTINGS_ENCRYPTION_KEY:
        raise HTTPException(status.HTTP_503_SERVICE_UNAVAILABLE, "SETTINGS_ENCRYPTION_KEY is not configured")
    try:
        value = validate_setting(key, body.value)
    except ValueError as exc:
        raise HTTPException(422, str(exc)) from exc
    if body.test:
        value = await _test_setting(request, conn, await current_settings(request, conn), key, value)
    async with get_write_lock():
        await save_setting(conn, cfg, key, value, verified=body.test)
        await audit(conn, actor, "setting", key, "value")
        await conn.commit()
    scheduler = getattr(request.app.state, "scheduler", None)
    if key == "DIGEST_CRON" and scheduler is not None and scheduler.running:
        from backend.scheduler import reschedule_digest

        reschedule_digest(scheduler, cfg, value)
    return {"key": key, "saved": True, "verified": body.test}


@router.delete("/api/settings/{key}", dependencies=[ADMIN_ONLY])
async def delete_setting(
    key: str,
    request: Request,
    actor: Actor = Depends(require_actor),
    conn: aiosqlite.Connection = Depends(get_conn),
) -> dict[str, Any]:
    """Forget the value saved in the UI; the .env value (if any) applies again."""
    if key not in SETTING_KEYS:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "unknown setting")
    async with get_write_lock():
        removed = await clear_setting(conn, key)
        if removed:
            await audit(conn, actor, "setting", key, "value")
        await conn.commit()
    scheduler = getattr(request.app.state, "scheduler", None)
    if removed and key == "DIGEST_CRON" and scheduler is not None and scheduler.running:
        from backend.scheduler import reschedule_digest

        cfg = base_settings(request)
        reschedule_digest(scheduler, cfg, cfg.DIGEST_CRON)
    return {"key": key, "cleared": removed}


# -- jobs ---------------------------------------------------------------------------------------


class TriggerIn(BaseModel):
    job: Literal["abs_sync", "health", "catalog_sync", "release_check", "narrator_scan", "digest",
                 "flush", "backup", "backup_verify", "usenet_sweep", "mam_search", "mam_recent"]


def _start(request: Request, job: str) -> dict[str, Any]:
    if not request.app.state.runner.start_background(job):
        raise HTTPException(status.HTTP_409_CONFLICT, f"{job} is already running")
    return {"job": job, "started": True}


@router.post("/api/abs/scan", status_code=status.HTTP_202_ACCEPTED)
async def abs_scan(request: Request, actor: Actor = Depends(require_actor)) -> dict[str, Any]:
    return _start(request, "abs_sync")


@router.post("/api/sync/trigger", status_code=status.HTTP_202_ACCEPTED, dependencies=[ADMIN_ONLY])
async def sync_trigger(body: TriggerIn, request: Request, actor: Actor = Depends(require_actor)) -> dict[str, Any]:
    return _start(request, body.job)


# -- notifications ------------------------------------------------------------------------------


@router.get("/api/notifications", dependencies=[ADMIN_ONLY])
async def notifications(
    status_filter: Literal["queued", "sent", "failed", "suppressed"] | None = Query(None, alias="status"),
    limit: int = 50,
    offset: int = 0,
    conn: aiosqlite.Connection = Depends(get_conn),
) -> list[dict[str, Any]]:
    limit, offset = page(limit, offset)
    where, params = ("WHERE delivery_status = ?", (status_filter,)) if status_filter else ("", ())
    rows = await fetch_all(
        conn,
        f"""
        SELECT id, event_type, delivery_status, attempts, created_at, sent_at, next_attempt_at, last_error,
               book_id, series_id, narrator_id, provider_name, payload
        FROM notifications_log {where} ORDER BY created_at DESC LIMIT ? OFFSET ?
        """,
        (*params, limit, offset),
    )
    for row in rows:
        payload = json.loads(row.pop("payload") or "{}")
        row["title"], row["body"] = dispatcher.format_event(row["event_type"], payload)
    return rows


@router.post("/api/notifications/{notification_id}/retry", dependencies=[ADMIN_ONLY])
async def notification_retry(
    notification_id: str, actor: Actor = Depends(require_actor), conn: aiosqlite.Connection = Depends(get_conn)
) -> dict[str, Any]:
    if not await dispatcher.retry(conn, notification_id):
        raise HTTPException(status.HTTP_404_NOT_FOUND, "no failed or queued notification with that id")
    return {"id": notification_id, "requeued": True}


# -- audit, hygiene, export ---------------------------------------------------------------------


@router.get("/api/audit", dependencies=[ADMIN_ONLY])
async def audit_log(
    entity_type: str | None = None,
    entity_id: str | None = None,
    limit: int = 100,
    offset: int = 0,
    conn: aiosqlite.Connection = Depends(get_conn),
) -> list[dict[str, Any]]:
    limit, offset = page(limit, offset)
    clauses, params = [], []
    if entity_type:
        clauses.append("entity_type = ?")
        params.append(entity_type)
    if entity_id:
        clauses.append("entity_id = ?")
        params.append(entity_id)
    where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
    return await fetch_all(
        conn, f"SELECT * FROM override_audit {where} ORDER BY id DESC LIMIT ? OFFSET ?", (*params, limit, offset)
    )


DISMISSED_SQL = """
    SELECT entity_id FROM override_audit o
    WHERE entity_type = 'book' AND field = 'hygiene_dismissed'
      AND id = (SELECT max(id) FROM override_audit o2 WHERE o2.entity_type = 'book'
                AND o2.field = 'hygiene_dismissed' AND o2.entity_id = o.entity_id)
      AND new_value = '1'
"""


@router.get("/api/hygiene", dependencies=[ADMIN_ONLY])
async def hygiene(request: Request, conn: aiosqlite.Connection = Depends(get_conn)) -> dict[str, Any]:
    rows = await fetch_all(
        conn,
        f"SELECT * FROM v_abs_hygiene WHERE abs_item_id NOT IN ({DISMISSED_SQL}) ORDER BY issue, author_name, title",
    )
    base = base_settings(request).ABS_URL
    groups: dict[str, list[dict[str, Any]]] = {}
    for row in rows:
        row["abs_link"] = f"{base}/item/{row['abs_item_id']}" if base else None
        groups.setdefault(row["issue"], []).append(row)
    return {"counts": {k: len(v) for k, v in groups.items()}, "issues": groups}


@router.post("/api/hygiene/{abs_item_id}/dismiss", dependencies=[ADMIN_ONLY])
async def hygiene_dismiss(
    abs_item_id: str, actor: Actor = Depends(require_actor), conn: aiosqlite.Connection = Depends(get_conn)
) -> dict[str, Any]:
    if await fetch_one(conn, "SELECT 1 FROM owned_items WHERE abs_item_id = ?", (abs_item_id,)) is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "library item not found")
    async with get_write_lock():
        await audit(conn, actor, "book", abs_item_id, "hygiene_dismissed", None, True)
        await conn.commit()
    return {"abs_item_id": abs_item_id, "dismissed": True}


@router.get("/api/export/overrides", dependencies=[ADMIN_ONLY])
async def export_overrides(conn: aiosqlite.Connection = Depends(get_conn)) -> dict[str, Any]:
    """Everything a person chose, for safekeeping or re-import (no secrets)."""
    series = await fetch_all(
        conn,
        """
        SELECT s.id, s.title, a.name AS author, s.tracking_mode, s.include_novellas, s.edition_preference,
               s.provider_mode, s.is_completed, s.mapping_locked, s.aliases_json, s.audible_series_asin,
               s.hardcover_series_id
        FROM series s JOIN authors a ON a.id = s.author_id
        WHERE s.tracking_mode <> 'full_series' OR s.include_novellas = 0 OR s.edition_preference <> 'standard'
           OR s.provider_mode <> 'auto' OR s.is_completed = 1 OR s.mapping_locked = 1 OR s.aliases_json IS NOT NULL
        ORDER BY a.name, s.title
        """,
    )
    authors = await fetch_all(
        conn,
        "SELECT id, name, ignored, watch_new_series, aliases_json FROM authors "
        "WHERE ignored = 1 OR watch_new_series = 1 OR aliases_json IS NOT NULL ORDER BY name",
    )
    books = await fetch_all(
        conn,
        "SELECT id, title, asin, ownership_status, manual_sequence, match_confidence FROM books "
        "WHERE ownership_status = 'ignored' OR manual_sequence IS NOT NULL ORDER BY title",
    )
    narrators = await fetch_all(conn, "SELECT id, name FROM narrators WHERE followed = 1 ORDER BY name")
    dismissed = [r["entity_id"] for r in await fetch_all(conn, DISMISSED_SQL)]
    return {"exported_at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"), "series": series, "authors": authors,
            "books": books, "followed_narrators": narrators, "hygiene_dismissed": dismissed}


# -- calendar -----------------------------------------------------------------------------------


@router.get("/calendar/{token}.ics", include_in_schema=False)
async def calendar(token: str, request: Request, conn: aiosqlite.Connection = Depends(get_conn)) -> Response:
    expected = base_settings(request).CALENDAR_TOKEN
    if not expected or not hmac.compare_digest(token.encode(), expected.encode()):
        raise HTTPException(status.HTTP_404_NOT_FOUND)
    today = datetime.now(ZoneInfo(base_settings(request).TZ)).date()
    body = await build_calendar(conn, today)
    return Response(body, media_type="text/calendar; charset=utf-8", headers={"Cache-Control": "no-store"})
