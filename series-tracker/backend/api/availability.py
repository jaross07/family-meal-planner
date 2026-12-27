"""Availability routes: Usenet (backend/availability.py) and MyAnonamouse (backend/mam.py).

Everyone signed in can see where a book is available and check a book now. Only Audiobookshelf
admins can send a release to SABnzbd (Justin's choice). MyAnonamouse is for admins only: it searches
with Justin's account, and its links need one.
"""

from __future__ import annotations

import logging
from typing import Any

import aiosqlite
from fastapi import APIRouter, Depends, HTTPException, Request, status
from pydantic import BaseModel, Field

from backend.api.deps import base_settings, current_settings, get_conn, require_row
from backend.audit import audit
from backend.auth import Actor, require_actor
from backend.availability import AlreadySent, SendError, availability_for, search_usenet, send_to_sabnzbd, usenet_status
from backend.db import get_write_lock
from backend.login import is_admin, require_admin
from backend.mam import MAM, MamUnavailable, check_book, mam_status, recent_errors, resume
from backend.providers.base import ProviderError

router = APIRouter()
logger = logging.getLogger(__name__)


def _visible(request: Request, found: dict[str, Any]) -> dict[str, Any]:
    """``found`` without the MyAnonamouse part for people who aren't admins."""
    if is_admin(request):
        return found
    return {**found, "checks": {k: v for k, v in found["checks"].items() if k != MAM},
            "hits": [h for h in found["hits"] if h["source"] != MAM]}


@router.get("/api/availability/status")
async def availability_status(request: Request, conn: aiosqlite.Connection = Depends(get_conn)) -> dict[str, Any]:
    cfg = await current_settings(request, conn)
    admin = is_admin(request)
    usenet = await usenet_status(conn, cfg)
    return {"usenet": {**usenet, "can_send": admin and usenet["send_configured"]},
            "mam": await mam_status(conn, cfg) if admin and cfg.mam_configured else None}


@router.get("/api/mam/errors", dependencies=[Depends(require_admin)])
async def mam_errors(conn: aiosqlite.Connection = Depends(get_conn)) -> list[dict[str, Any]]:
    """The newest failed MyAnonamouse requests, for admins. /api/health only shows counts."""
    return await recent_errors(conn)


@router.post("/api/mam/resume", dependencies=[Depends(require_admin)])
async def mam_resume(actor: Actor = Depends(require_actor), conn: aiosqlite.Connection = Depends(get_conn)) -> dict[str, bool]:
    """Turn the search back on after too many errors turned it off."""
    async with get_write_lock():
        resumed = await resume(conn)
        if resumed:
            await audit(conn, actor, "setting", "MAM_ID", "resumed")
        await conn.commit()
    return {"resumed": resumed}


@router.get("/api/books/{book_id}/availability")
async def book_availability(book_id: str, request: Request, conn: aiosqlite.Connection = Depends(get_conn)) -> dict[str, Any]:
    await require_row(conn, "books", book_id)
    return _visible(request, await availability_for(conn, book_id))


@router.post("/api/books/{book_id}/usenet/search")
async def book_usenet_search(book_id: str, request: Request, actor: Actor = Depends(require_actor),
                             conn: aiosqlite.Connection = Depends(get_conn)) -> dict[str, Any]:
    """Search Prowlarr for this book now and store what matched."""
    await require_row(conn, "books", book_id)
    cfg = await current_settings(request, conn)
    if not cfg.usenet_search_configured:
        raise HTTPException(status.HTTP_503_SERVICE_UNAVAILABLE, "Usenet search is not set up (PROWLARR_URL and PROWLARR_API_KEY).")
    return _visible(request, await search_usenet(conn, cfg, book_id, transport=request.app.state.transport))


@router.post("/api/books/{book_id}/mam/search", dependencies=[Depends(require_admin)])
async def book_mam_search(book_id: str, request: Request, actor: Actor = Depends(require_actor),
                          conn: aiosqlite.Connection = Depends(get_conn)) -> dict[str, Any]:
    """Search MyAnonamouse for this book now (admins only; counts toward the daily limit)."""
    await require_row(conn, "books", book_id)
    cfg = await current_settings(request, conn)
    if not cfg.mam_configured:
        raise HTTPException(status.HTTP_503_SERVICE_UNAVAILABLE, "MyAnonamouse search is not set up (MAM_ID).")
    try:
        await check_book(conn, base_settings(request), book_id, transport=request.app.state.transport)
    except LookupError as exc:
        raise HTTPException(status.HTTP_404_NOT_FOUND, str(exc)) from exc
    except MamUnavailable as exc:
        raise HTTPException(status.HTTP_429_TOO_MANY_REQUESTS, f"Not searched: {exc}.") from exc
    except ProviderError as exc:
        raise HTTPException(status.HTTP_502_BAD_GATEWAY, f"The search failed: {exc}") from exc
    return await availability_for(conn, book_id)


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
