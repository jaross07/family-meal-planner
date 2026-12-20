"""Removal list routes (December 20, 2026). See backend/removals.py for the rules.

Everyone signed in: list, mark a book or series no longer wanted, withdraw their own mark, and say
"I still want this" on someone else's. ABS admins: Keep, Removed (deleted by hand) and Delete from
server, which deletes the library items and their files in Audiobookshelf.
"""

from __future__ import annotations

import logging
import uuid
from typing import Any, Literal

import aiosqlite
import httpx
from fastapi import APIRouter, Depends, HTTPException, Request, status
from pydantic import BaseModel, Field

from backend.api.deps import current_settings, fetch_all, fetch_one, get_conn, require_row
from backend.audit import audit
from backend.auth import Actor, require_actor
from backend.db import get_write_lock
from backend.edition_coverage import refresh_edition_coverage
from backend.login import require_admin
from backend.removals import (
    close_as_removed,
    close_emptied,
    covered_items,
    frozen_items,
    listening_for,
    mark_items_gone,
    open_request_items,
    refresh_user_progress,
)

router = APIRouter()
logger = logging.getLogger(__name__)
ADMIN_ONLY = Depends(require_admin)
DECIDED_SHOWN_DAYS = 30  # kept and removed entries stay visible this long


def _viewer(request: Request) -> tuple[str | None, bool]:
    """(username, is_admin) of whoever is looking. Without a sign-in session (the write secret, or
    sign-in turned off) the caller is treated as an admin, as require_admin does."""
    user = getattr(request.state, "user", None)
    if user is not None:
        return user.username, user.is_admin
    return None, True


async def _describe(conn: aiosqlite.Connection, req: dict[str, Any], base_url: str | None,
                    me: str | None) -> dict[str, Any]:
    if req["kind"] == "book":
        target = await fetch_one(
            conn,
            "SELECT b.title, b.series_id, b.cover_path IS NOT NULL AS has_cover, a.name AS author_name, "
            "s.title AS series_title, b.sequence FROM books b JOIN authors a ON a.id = b.author_id "
            "LEFT JOIN series s ON s.id = b.series_id WHERE b.id = ?", (req["book_id"],))
    else:
        target = await fetch_one(
            conn,
            "SELECT s.title, s.id AS series_id, 0 AS has_cover, a.name AS author_name, NULL AS series_title, "
            "NULL AS sequence FROM series s JOIN authors a ON a.id = s.author_id WHERE s.id = ?", (req["series_id"],))
    target = target or {"title": "(no longer in the tracker)", "series_id": None, "has_cover": 0,
                        "author_name": None, "series_title": None, "sequence": None}
    items = await covered_items(conn, req) if req["status"] == "open" else frozen_items(req)
    for item in items:
        item["abs_link"] = f"{base_url}/item/{item['abs_item_id']}" if base_url and req["status"] == "open" else None
    objections = await fetch_all(
        conn, "SELECT username, created_at FROM removal_objections WHERE request_id = ? ORDER BY created_at",
        (req["id"],))
    listening = await listening_for(conn, req, [i["abs_item_id"] for i in items]) if req["status"] == "open" else []
    # The warning is about other people: the one who asked knows what they listen to.
    others = [r for r in listening if r["username"] != req["requested_by"]]
    return {
        "id": req["id"], "kind": req["kind"], "book_id": req["book_id"], "series_id": req["series_id"] or target["series_id"],
        "title": target["title"], "author_name": target["author_name"], "series_title": target["series_title"],
        "sequence": target["sequence"], "has_cover": bool(target["has_cover"]),
        "requested_by": req["requested_by"], "note": req["note"], "status": req["status"],
        "created_at": req["created_at"], "decided_by": req["decided_by"], "decided_at": req["decided_at"],
        "items": items, "size_bytes": sum(i.get("size_bytes") or 0 for i in items),
        "still_wanted_by": objections, "listening": listening,
        "warning": any(r["in_progress"] or r["recent"] for r in others) or bool(objections),
        "mine": me is not None and me == req["requested_by"],
        "i_still_want": me is not None and any(o["username"] == me for o in objections),
    }


@router.get("/api/removals")
async def list_removals(request: Request, conn: aiosqlite.Connection = Depends(get_conn)) -> dict[str, Any]:
    """Open requests, and the ones kept or removed in the last 30 days."""
    cfg = await current_settings(request, conn)
    listening_fresh = await refresh_user_progress(conn, cfg, transport=request.app.state.transport)
    reqs = await fetch_all(
        conn,
        f"""SELECT * FROM removal_requests
            WHERE status = 'open'
               OR (status IN ('kept', 'removed') AND decided_at >= datetime('now', '-{DECIDED_SHOWN_DAYS} days'))
            ORDER BY status <> 'open', CASE WHEN status = 'open' THEN created_at ELSE decided_at END DESC""",
    )
    me, _ = _viewer(request)
    base = cfg.ABS_URL.rstrip("/") if cfg.ABS_URL else None
    out = [await _describe(conn, r, base, me) for r in reqs]
    open_rows = [r for r in out if r["status"] == "open"]
    return {"requests": out, "open_count": len(open_rows),
            "open_bytes": sum(r["size_bytes"] for r in open_rows), "listening_fresh": listening_fresh}


@router.get("/api/removals/targets")
async def removal_targets(conn: aiosqlite.Connection = Depends(get_conn)) -> dict[str, Any]:
    """Open requests by book and series id, for the buttons on books and series."""
    rows = await fetch_all(conn, "SELECT id, kind, book_id, series_id, requested_by FROM removal_requests "
                                 "WHERE status = 'open'")
    return {"books": {r["book_id"]: r for r in rows if r["kind"] == "book"},
            "series": {r["series_id"]: r for r in rows if r["kind"] == "series"}}


class RemovalIn(BaseModel):
    kind: Literal["book", "series"]
    book_id: str | None = None
    series_id: str | None = None
    note: str | None = Field(default=None, max_length=500)


@router.post("/api/removals", status_code=status.HTTP_201_CREATED)
async def create_removal(body: RemovalIn, actor: Actor = Depends(require_actor),
                         conn: aiosqlite.Connection = Depends(get_conn)) -> dict[str, Any]:
    target_id = body.book_id if body.kind == "book" else body.series_id
    if not target_id:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_ENTITY, f"{body.kind}_id is required")
    note = (body.note or "").strip() or None
    req = {"id": str(uuid.uuid4()), "kind": body.kind, "book_id": body.book_id if body.kind == "book" else None,
           "series_id": body.series_id if body.kind == "series" else None}
    async with get_write_lock():
        if body.kind == "book":
            book = await require_row(conn, "books", target_id)
            if book["ownership_status"] not in ("owned", "owned_via_omnibus") or not book["abs_item_id"]:
                raise HTTPException(status.HTTP_409_CONFLICT, "only a book on the server can be marked")
            in_series = await fetch_one(
                conn, "SELECT 1 FROM removal_requests r JOIN book_series bs ON bs.series_id = r.series_id "
                "WHERE r.status = 'open' AND r.kind = 'series' AND bs.book_id = ?", (target_id,))
            if in_series:
                raise HTTPException(status.HTTP_409_CONFLICT, "its whole series is already on the removal list")
        else:
            await require_row(conn, "series", target_id)
        if not await covered_items(conn, req):
            raise HTTPException(status.HTTP_409_CONFLICT, "nothing of it is on the server")
        dupe = await fetch_one(
            conn, f"SELECT requested_by FROM removal_requests WHERE status = 'open' AND {body.kind}_id = ? "
            "AND kind = ?", (target_id, body.kind))
        if dupe:
            raise HTTPException(status.HTTP_409_CONFLICT, f"already on the removal list (marked by {dupe['requested_by']})")
        await conn.execute(
            "INSERT INTO removal_requests (id, kind, book_id, series_id, requested_by, note) VALUES (?, ?, ?, ?, ?, ?)",
            (req["id"], body.kind, req["book_id"], req["series_id"], actor.name, note))
        await audit(conn, actor, body.kind, target_id, "removal_requested", None, note or True)
        await conn.commit()
    return {"id": req["id"], "status": "open"}


async def _open_request(conn: aiosqlite.Connection, request_id: str) -> dict[str, Any]:
    req = await fetch_one(conn, "SELECT * FROM removal_requests WHERE id = ?", (request_id,))
    if req is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "removal request not found")
    if req["status"] != "open":
        raise HTTPException(status.HTTP_409_CONFLICT, f"this request was already {req['status']}")
    return req


def _target(req: dict[str, Any]) -> tuple[str, str]:
    return req["kind"], req["book_id"] if req["kind"] == "book" else req["series_id"]


@router.delete("/api/removals/{request_id}")
async def withdraw_removal(request_id: str, request: Request, actor: Actor = Depends(require_actor),
                           conn: aiosqlite.Connection = Depends(get_conn)) -> dict[str, Any]:
    """The person who asked (or an admin) takes the mark back."""
    me, admin = _viewer(request)
    async with get_write_lock():
        req = await _open_request(conn, request_id)
        if not admin and me != req["requested_by"]:
            raise HTTPException(status.HTTP_403_FORBIDDEN, "only the person who marked it can take it back")
        await conn.execute("UPDATE removal_requests SET status = 'withdrawn', decided_by = ?, "
                           "decided_at = CURRENT_TIMESTAMP WHERE id = ?", (actor.name, request_id))
        await audit(conn, actor, *_target(req), "removal_requested", True, None)
        await conn.commit()
    return {"id": request_id, "status": "withdrawn"}


class StillWantIn(BaseModel):
    wanted: bool = True


@router.put("/api/removals/{request_id}/still-want")
async def still_want(request_id: str, body: StillWantIn, actor: Actor = Depends(require_actor),
                     conn: aiosqlite.Connection = Depends(get_conn)) -> dict[str, Any]:
    async with get_write_lock():
        req = await _open_request(conn, request_id)
        if actor.name == req["requested_by"]:
            raise HTTPException(status.HTTP_409_CONFLICT, "you marked this one; take the mark back instead")
        if body.wanted:
            await conn.execute("INSERT OR IGNORE INTO removal_objections (request_id, username) VALUES (?, ?)",
                               (request_id, actor.name))
        else:
            await conn.execute("DELETE FROM removal_objections WHERE request_id = ? AND username = ?",
                               (request_id, actor.name))
        await conn.commit()
    return {"id": request_id, "i_still_want": body.wanted}


class DecideIn(BaseModel):
    decision: Literal["kept", "removed"]


@router.post("/api/removals/{request_id}/decide", dependencies=[ADMIN_ONLY])
async def decide_removal(request_id: str, body: DecideIn, actor: Actor = Depends(require_actor),
                         conn: aiosqlite.Connection = Depends(get_conn)) -> dict[str, Any]:
    """Keep, or record that it was deleted by hand. A removed series stops being tracked now; its
    books become ignored when the ABS sync sees their items are gone."""
    async with get_write_lock():
        req = await _open_request(conn, request_id)
        if body.decision == "kept":
            await conn.execute("UPDATE removal_requests SET status = 'kept', decided_by = ?, "
                               "decided_at = CURRENT_TIMESTAMP WHERE id = ?", (actor.name, request_id))
        else:
            await close_as_removed(conn, req, actor.name, await covered_items(conn, req))
        await audit(conn, actor, *_target(req), "removal_decision", None, body.decision)
        await conn.commit()
    return {"id": request_id, "status": body.decision}


class DeleteIn(BaseModel):
    # Exactly the items the confirm step showed, so a sync that added a book in between can't widen
    # what gets deleted.
    abs_item_ids: list[str] = Field(min_length=1, max_length=500)


@router.post("/api/removals/{request_id}/delete", dependencies=[ADMIN_ONLY])
async def delete_from_server(request_id: str, body: DeleteIn, request: Request, actor: Actor = Depends(require_actor),
                             conn: aiosqlite.Connection = Depends(get_conn)) -> dict[str, Any]:
    """Delete the request's library items and their files in Audiobookshelf."""
    cfg = await current_settings(request, conn)
    if not cfg.has_abs_credentials:
        raise HTTPException(status.HTTP_503_SERVICE_UNAVAILABLE, "Audiobookshelf is not configured")
    req = await _open_request(conn, request_id)
    items = await covered_items(conn, req)
    if sorted(i["abs_item_id"] for i in items) != sorted(set(body.abs_item_ids)):
        raise HTTPException(status.HTTP_409_CONFLICT, "what this covers changed while you were looking; reload")

    kwargs: dict[str, Any] = {"timeout": 60.0}
    if request.app.state.transport is not None:
        kwargs["transport"] = request.app.state.transport
    deleted: list[str] = []
    failed: list[dict[str, str]] = []
    async with httpx.AsyncClient(**kwargs) as client:
        for item in items:
            try:
                resp = await client.delete(f"{cfg.ABS_URL.rstrip('/')}/api/items/{item['abs_item_id']}",
                                           params={"hard": 1},
                                           headers={"Authorization": f"Bearer {cfg.ABS_API_TOKEN}"})
                if resp.status_code == 404 or resp.is_success:  # 404: already gone
                    deleted.append(item["abs_item_id"])
                else:
                    failed.append({"title": item["title"], "error": f"Audiobookshelf answered {resp.status_code}"})
            except httpx.HTTPError as exc:
                failed.append({"title": item["title"], "error": f"couldn't reach Audiobookshelf ({type(exc).__name__})"})
    logger.info("removal %s: deleted %d library items in ABS, %d failed", request_id, len(deleted), len(failed))

    async with get_write_lock():
        before = await open_request_items(conn)
        await mark_items_gone(conn, deleted, removed=True)
        for item in items:
            if item["abs_item_id"] in deleted:
                await audit(conn, actor, *_target(req), "deleted_from_server", None, item["title"])
        if not failed:
            current = await fetch_one(conn, "SELECT status FROM removal_requests WHERE id = ?", (request_id,))
            if current and current["status"] == "open":
                await close_as_removed(conn, req, actor.name, items)
        # A marked book inside a series that was just deleted: its own request is done too.
        await close_emptied(conn, before, actor.name)
        await refresh_edition_coverage(conn)
        await conn.commit()
    return {"id": request_id, "deleted": len(deleted), "failed": failed,
            "status": "open" if failed else "removed"}
