"""Usenet availability routes (Phase 2, December 21, 2026). See backend/availability.py.

Everyone signed in can see where a book is available and check a book now. Only Audiobookshelf
admins can send a release to SABnzbd (Justin's choice).
"""

from __future__ import annotations

import logging
from typing import Any

import aiosqlite
from fastapi import APIRouter, Depends, HTTPException, Request, status
from pydantic import BaseModel, Field

from backend.api.deps import current_settings, get_conn, require_row
from backend.audit import audit
from backend.auth import Actor, require_actor
from backend.availability import AlreadySent, SendError, availability_for, search_usenet, send_to_sabnzbd, usenet_status
from backend.db import get_write_lock
from backend.login import require_admin

router = APIRouter()
logger = logging.getLogger(__name__)


@router.get("/api/availability/status")
async def availability_status(request: Request, conn: aiosqlite.Connection = Depends(get_conn)) -> dict[str, Any]:
    cfg = await current_settings(request, conn)
    user = getattr(request.state, "user", None)
    can_send = user is None or user.is_admin  # as require_admin: no session = script or sign-in off
    usenet = await usenet_status(conn, cfg)
    return {"usenet": {**usenet, "can_send": can_send and usenet["send_configured"]}}


@router.get("/api/books/{book_id}/availability")
async def book_availability(book_id: str, conn: aiosqlite.Connection = Depends(get_conn)) -> dict[str, Any]:
    await require_row(conn, "books", book_id)
    return await availability_for(conn, book_id)


@router.post("/api/books/{book_id}/usenet/search")
async def book_usenet_search(book_id: str, request: Request, actor: Actor = Depends(require_actor),
                             conn: aiosqlite.Connection = Depends(get_conn)) -> dict[str, Any]:
    """Search Prowlarr for this book now and store what matched."""
    await require_row(conn, "books", book_id)
    cfg = await current_settings(request, conn)
    if not cfg.usenet_search_configured:
        raise HTTPException(status.HTTP_503_SERVICE_UNAVAILABLE, "Usenet search is not set up (PROWLARR_URL and PROWLARR_API_KEY).")
    return await search_usenet(conn, cfg, book_id, transport=request.app.state.transport)


class SendIn(BaseModel):
    guid: str = Field(min_length=1, max_length=2000)


@router.post("/api/books/{book_id}/usenet/send", dependencies=[Depends(require_admin)])
async def book_usenet_send(book_id: str, body: SendIn, request: Request, actor: Actor = Depends(require_actor),
                           conn: aiosqlite.Connection = Depends(get_conn)) -> dict[str, Any]:
    """Send one of the book's matching releases to SABnzbd (admins only)."""
    await require_row(conn, "books", book_id)
    cfg = await current_settings(request, conn)
    if not (cfg.usenet_search_configured and cfg.usenet_send_configured):
        raise HTTPException(status.HTTP_503_SERVICE_UNAVAILABLE, "Sending to SABnzbd is not set up.")
    try:
        result = await send_to_sabnzbd(conn, cfg, book_id, body.guid, actor.name, transport=request.app.state.transport)
    except LookupError as exc:
        raise HTTPException(status.HTTP_404_NOT_FOUND, str(exc)) from exc
    except AlreadySent as exc:
        raise HTTPException(status.HTTP_409_CONFLICT, str(exc)) from exc
    except SendError as exc:
        logger.warning("SABnzbd send for %s failed: %s", book_id, exc)
        raise HTTPException(status.HTTP_502_BAD_GATEWAY, f"Couldn't send it to SABnzbd: {exc}") from exc
    async with get_write_lock():
        await audit(conn, actor, "book", book_id, "usenet_send", None, body.guid[:200])
        if result["marked_acquiring"]:
            await audit(conn, actor, "book", book_id, "ownership_status", "missing", "pending_ingest")
        await conn.commit()
    return result
