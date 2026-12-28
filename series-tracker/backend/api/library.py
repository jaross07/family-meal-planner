"""Library routes: dashboard, search, series, books, authors, narrators, watchlist, covers."""

from __future__ import annotations

import asyncio
import json
import logging
import re
from dataclasses import asdict
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Literal

import aiosqlite
import httpx
from fastapi import APIRouter, Depends, HTTPException, Query, Request, status
from fastapi.responses import FileResponse, JSONResponse
from pydantic import BaseModel, Field

from backend.api.deps import base_settings, current_settings, fetch_all, fetch_one, get_conn, page, require_row
from backend.audit import audit, audit_changes
from backend.auth import Actor, require_actor
from backend.db import get_write_lock
from backend.catalog_sync import sync_catalog
from backend.config import Settings
from backend.discovery import add_watch_author, add_watch_series, look_up_author, resolve_author
from backend.login import is_admin
from backend.edition_coverage import refresh_edition_coverage
from backend.jobs import local_today
from backend.matcher import (
    apply_omnibus_ownership,
    boxes_are_volumes,
    mark_title_box_sets,
    release_uncovered_volumes,
    series_entries,
)
from backend.normalize import normalize_text, parse_sequence
from backend.providers.audible import AudibleProvider
from backend.providers.base import ProviderError
from backend.providers.editions import is_placeholder
from backend.watch_link import NOT_FOUND_ELSEWHERE, NOT_ON_AUDIBLE, LinkError, parse_link, resolve_link, watch_book

router = APIRouter()
logger = logging.getLogger(__name__)

OWNED = ("owned", "owned_via_omnibus")

# Columns shared by every book list. slip_count = date changes after the first assignment, only
# for books not yet out or released in the last 3 months (Justin, December 20, 2026: an old
# book's slip is noise). The full history stays at /api/books/{id}/date-history.
BOOK_COLUMNS = """
    b.id, b.title, b.sequence, b.series_id, b.author_id, b.asin, b.isbn, b.edition_type, b.is_omnibus,
    b.release_date, b.release_status, b.ownership_status, b.match_confidence, b.narrator_mismatch,
    b.audible_plus, b.price_list, b.price_sale, b.price_currency, b.cover_path IS NOT NULL AS has_cover,
    b.omnibus_start, b.omnibus_end, b.omnibus_locked, b.covered_by_edition, b.watched,
    b.abs_item_id IS NOT NULL AS on_server,
    CASE WHEN b.release_status <> 'released' OR b.release_date >= date('now', '-3 months')
         THEN (SELECT count(*) FROM release_date_history h WHERE h.book_id = b.id AND h.old_date IS NOT NULL)
         ELSE 0 END AS slip_count,
    (SELECT group_concat(n.name, ', ') FROM book_narrators bn JOIN narrators n ON n.id = bn.narrator_id
      WHERE bn.book_id = b.id) AS narrators,
    (SELECT c.match_count FROM availability_checks c WHERE c.book_id = b.id AND c.source = 'usenet') AS usenet_matches,
    (SELECT c.checked_at FROM availability_checks c WHERE c.book_id = b.id AND c.source = 'usenet') AS usenet_checked_at
"""
# Added for Audiobookshelf admins only: the MyAnonamouse search runs on Justin's account.
MAM_COLUMNS = """,
    (SELECT c.match_count FROM availability_checks c WHERE c.book_id = b.id AND c.source = 'mam') AS mam_matches,
    (SELECT c.checked_at FROM availability_checks c WHERE c.book_id = b.id AND c.source = 'mam') AS mam_checked_at
"""

# A wanted book is listed under the series it is wanted in, which is its main series unless that
# one is ignored and another of its series is tracked (migration 009).
WANTED_COLUMNS = BOOK_COLUMNS.replace(
    "b.sequence, b.series_id,", "m.wanted_sequence AS sequence, m.wanted_series_id AS series_id,", 1)
assert WANTED_COLUMNS != BOOK_COLUMNS

# Wanted counts per series, computed once and joined (as ``wc``): v_missing_books picks each book's
# series in a subquery, so a per-series correlated count would evaluate the view once per series.
WANTED_COUNTS = """
    LEFT JOIN (SELECT wanted_series_id AS series_id,
                      sum(release_status = 'released') AS missing_count,
                      sum(release_status <> 'released') AS upcoming_count
               FROM v_missing_books WHERE wanted_series_id IS NOT NULL GROUP BY wanted_series_id) wc
      ON wc.series_id = s.id
"""


# -- dashboard & search -------------------------------------------------------------------------


@router.get("/api/dashboard/stats")
async def dashboard(request: Request, conn: aiosqlite.Connection = Depends(get_conn)) -> dict[str, Any]:
    buckets = {r["release_status"]: r["n"] for r in await fetch_all(
        conn, "SELECT release_status, count(*) AS n FROM v_missing_books GROUP BY 1")}
    counts = await fetch_one(
        conn,
        """
        SELECT (SELECT count(*) FROM books WHERE ownership_status IN ('owned', 'owned_via_omnibus')) AS owned,
               (SELECT count(*) FROM books WHERE match_confidence = 'needs_review'
                  AND ownership_status = 'missing') AS needs_review,
               (SELECT count(*) FROM series WHERE tracking_mode <> 'ignored') AS series_tracked,
               (SELECT count(*) FROM authors WHERE ignored = 0) AS authors,
               (SELECT count(*) FROM narrators WHERE followed = 1) AS narrators_followed,
               (SELECT count(*) FROM authors WHERE watch_new_series = 1 AND ignored = 0) AS authors_followed,
               (SELECT count(*) FROM books WHERE ownership_status = 'pending_ingest') AS acquiring,
               (SELECT count(*) FROM notifications_log WHERE delivery_status = 'failed') AS notifications_failed,
               (SELECT count(*) FROM removal_requests WHERE status = 'open') AS removals_open
        """,
    )
    runs = await fetch_all(
        conn,
        """
        SELECT job_type, status, started_at, finished_at, items_processed, new_missing_count, new_upcoming_count,
               CASE WHEN status = 'failed' THEN error_summary END AS error
        FROM sync_runs r WHERE started_at = (SELECT max(started_at) FROM sync_runs r2 WHERE r2.job_type = r.job_type)
        ORDER BY job_type
        """,
    )
    if not is_admin(request):  # shown in Settings, which is for admins
        for run in runs:
            run.pop("error")
    return {"missing": buckets.get("released", 0), "upcoming": buckets.get("upcoming", 0),
            "tba": buckets.get("tba", 0), **(counts or {}), "last_runs": runs}


_TOKEN_RE = re.compile(r"[\w]+", re.UNICODE)


def fts_query(text: str) -> str | None:
    """User text -> safe FTS5 query: each word quoted, prefix-matched, all required."""
    tokens = _TOKEN_RE.findall(text or "")[:8]
    if not tokens:
        return None
    return " ".join(f'"{t}"*' for t in tokens)


@router.get("/api/search")
async def search(q: str = Query(min_length=1, max_length=200), limit: int = 25,
                 conn: aiosqlite.Connection = Depends(get_conn)) -> list[dict[str, Any]]:
    query = fts_query(q)
    if query is None:
        return []
    return await fetch_all(
        conn,
        """
        SELECT entity_type, entity_id, author_name, series_title, book_title, narrator, asin
        FROM search_fts WHERE search_fts MATCH ? ORDER BY rank LIMIT ?
        """,
        (query, max(1, min(limit, 100))),
    )


# -- series -------------------------------------------------------------------------------------


@router.get("/api/series")
async def list_series(
    q: str | None = None,
    author_id: str | None = None,
    tracking_mode: Literal["full_series", "future_only", "ignored"] | None = None,
    has_missing: bool | None = None,
    unlinked: bool | None = Query(None, description="No Audible or Hardcover id yet"),
    limit: int = 50,
    offset: int = 0,
    conn: aiosqlite.Connection = Depends(get_conn),
) -> list[dict[str, Any]]:
    limit, offset = page(limit, offset)
    clauses: list[str] = []
    params: list[Any] = []
    if q:
        clauses.append("(s.normalized_title LIKE ? OR a.normalized_name LIKE ?)")
        like = f"%{normalize_text(q)}%"
        params += [like, like]
    if author_id:
        clauses.append("s.author_id = ?")
        params.append(author_id)
    if tracking_mode:
        clauses.append("s.tracking_mode = ?")
        params.append(tracking_mode)
    if has_missing is not None:
        clauses.append(("" if has_missing else "NOT ") + "COALESCE(wc.missing_count + wc.upcoming_count, 0) > 0")
    if unlinked:
        clauses.append("s.audible_series_asin IS NULL AND s.hardcover_series_id IS NULL")
    where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
    return await fetch_all(
        conn,
        f"""
        SELECT s.id, s.title, s.author_id, a.name AS author_name, a.watch_new_series AS author_watch_new_series,
               s.tracking_mode, s.include_novellas,
               s.edition_preference, s.provider_mode, s.is_completed, s.mapping_locked, s.last_synced_at,
               s.audible_series_asin, s.hardcover_series_id,
               (SELECT count(*) FROM book_series bs JOIN books b ON b.id = bs.book_id
                 WHERE bs.series_id = s.id AND b.ownership_status IN ('owned', 'owned_via_omnibus')) AS owned_count,
               COALESCE(wc.missing_count, 0) AS missing_count, COALESCE(wc.upcoming_count, 0) AS upcoming_count
        FROM series s JOIN authors a ON a.id = s.author_id
        {WANTED_COUNTS}
        {where}
        ORDER BY a.name, s.title LIMIT ? OFFSET ?
        """,
        (*params, limit, offset),
    )


@router.get("/api/series/{series_id}")
async def get_series(series_id: str, request: Request, conn: aiosqlite.Connection = Depends(get_conn)) -> dict[str, Any]:
    series = await fetch_one(
        conn, "SELECT s.*, a.name AS author_name, a.watch_new_series AS author_watch_new_series "
        "FROM series s JOIN authors a ON a.id = s.author_id WHERE s.id = ?",
        (series_id,))
    if series is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "series not found")
    series["aliases"] = json.loads(series.pop("aliases_json") or "[]")
    books = await fetch_all(
        conn,
        f"""
        SELECT {BOOK_COLUMNS}{MAM_COLUMNS if is_admin(request) else ''}, bs.sequence AS series_sequence, bs.sequence_num AS series_position, bs.is_primary,
               b.id IN (SELECT id FROM v_missing_books) AS wanted
        FROM book_series bs JOIN books b ON b.id = bs.book_id
        WHERE bs.series_id = ?
        ORDER BY bs.sequence_num IS NULL, bs.sequence_num, b.title
        """,
        (series_id,),
    )
    series["books"] = books
    return series


class SeriesChanges(BaseModel):
    tracking_mode: Literal["full_series", "future_only", "ignored"] | None = None
    include_novellas: bool | None = None
    edition_preference: Literal["standard", "dramatized", "both"] | None = None
    provider_mode: Literal["auto", "audible", "hardcover", "both", "apple", "community", "all"] | None = None
    is_completed: bool | None = None
    mapping_locked: bool | None = None


class SeriesBulk(BaseModel):
    ids: list[str] = Field(min_length=1, max_length=500)
    changes: SeriesChanges


async def _update_entities(
    conn: aiosqlite.Connection, actor: Actor, table: str, entity_type: str, ids: list[str], changes: dict[str, Any]
) -> int:
    """Apply ``changes`` to each id with one audit row per changed field, in one transaction."""
    assert table in {"series", "authors"}
    if not changes:
        raise HTTPException(422, "no changes given")
    stored = {k: (int(v) if isinstance(v, bool) else v) for k, v in changes.items()}
    updated = 0
    async with get_write_lock():
        for entity_id in dict.fromkeys(ids):
            before = await fetch_one(conn, f"SELECT * FROM {table} WHERE id = ?", (entity_id,))
            if before is None:
                await conn.rollback()
                raise HTTPException(status.HTTP_404_NOT_FOUND, f"{entity_type} {entity_id} not found")
            if await audit_changes(conn, actor, entity_type, entity_id, before, stored):
                cols = ", ".join(f"{k} = ?" for k in stored)
                await conn.execute(f"UPDATE {table} SET {cols}, updated_at = CURRENT_TIMESTAMP WHERE id = ?",
                                   (*stored.values(), entity_id))
                updated += 1
        if updated and table == "series":
            await refresh_edition_coverage(conn)  # edition_preference decides what is hidden
        await conn.commit()
    return updated


@router.put("/api/series/bulk")
async def series_bulk(body: SeriesBulk, actor: Actor = Depends(require_actor),
                      conn: aiosqlite.Connection = Depends(get_conn)) -> dict[str, Any]:
    changes = body.changes.model_dump(exclude_none=True)
    return {"updated": await _update_entities(conn, actor, "series", "series", body.ids, changes)}


class EditionIn(BaseModel):
    edition_preference: Literal["standard", "dramatized", "both"]


@router.put("/api/series/{series_id}/edition-preference")
async def series_edition(series_id: str, body: EditionIn, actor: Actor = Depends(require_actor),
                         conn: aiosqlite.Connection = Depends(get_conn)) -> dict[str, Any]:
    await _update_entities(conn, actor, "series", "series", [series_id], body.model_dump())
    return {"id": series_id, **body.model_dump()}


class LockIn(BaseModel):
    mapping_locked: bool


@router.put("/api/series/{series_id}/lock")
async def series_lock(series_id: str, body: LockIn, actor: Actor = Depends(require_actor),
                      conn: aiosqlite.Connection = Depends(get_conn)) -> dict[str, Any]:
    await _update_entities(conn, actor, "series", "series", [series_id], body.model_dump())
    return {"id": series_id, **body.model_dump()}


class ProviderIdsIn(BaseModel):
    audible_series_asin: str | None = Field(None, pattern=r"^[A-Z0-9]{10}$")
    hardcover_series_id: int | None = Field(None, ge=1)


@router.put("/api/series/{series_id}/provider-ids")
async def series_provider_ids(series_id: str, body: ProviderIdsIn, actor: Actor = Depends(require_actor),
                              conn: aiosqlite.Connection = Depends(get_conn)) -> dict[str, Any]:
    """Point a series at the right upstream series by hand; this also locks the mapping."""
    changes = {**body.model_dump(), "mapping_locked": True}
    await _update_entities(conn, actor, "series", "series", [series_id], changes)
    return {"id": series_id, **changes}


class AliasesIn(BaseModel):
    aliases: list[str] = Field(max_length=50)


async def _set_aliases(conn: aiosqlite.Connection, actor: Actor, table: str, entity_type: str, entity_id: str,
                       aliases: list[str]) -> list[str]:
    clean = sorted({a.strip() for a in aliases if a.strip()})
    value = json.dumps(clean) if clean else None
    await _update_entities(conn, actor, table, entity_type, [entity_id], {"aliases_json": value})
    return clean


@router.put("/api/series/{series_id}/aliases")
async def series_aliases(series_id: str, body: AliasesIn, actor: Actor = Depends(require_actor),
                         conn: aiosqlite.Connection = Depends(get_conn)) -> dict[str, Any]:
    return {"id": series_id, "aliases": await _set_aliases(conn, actor, "series", "series", series_id, body.aliases)}


# -- authors ------------------------------------------------------------------------------------


class AuthorChanges(BaseModel):
    ignored: bool | None = None
    watch_new_series: bool | None = None


class AuthorBulk(BaseModel):
    ids: list[str] = Field(min_length=1, max_length=500)
    changes: AuthorChanges


@router.put("/api/authors/bulk")
async def authors_bulk(body: AuthorBulk, actor: Actor = Depends(require_actor),
                       conn: aiosqlite.Connection = Depends(get_conn)) -> dict[str, Any]:
    changes = body.changes.model_dump(exclude_none=True)
    return {"updated": await _update_entities(conn, actor, "authors", "author", body.ids, changes)}


@router.put("/api/authors/{author_id}/aliases")
async def author_aliases(author_id: str, body: AliasesIn, actor: Actor = Depends(require_actor),
                         conn: aiosqlite.Connection = Depends(get_conn)) -> dict[str, Any]:
    return {"id": author_id, "aliases": await _set_aliases(conn, actor, "authors", "author", author_id, body.aliases)}


# -- books --------------------------------------------------------------------------------------


@router.get("/api/books/missing")
async def books_missing(
    request: Request,
    series_id: str | None = None,
    author_id: str | None = None,
    deals_only: bool = False,
    usenet_only: bool = False,
    mam_only: bool = False,
    limit: int = 100,
    offset: int = 0,
    conn: aiosqlite.Connection = Depends(get_conn),
) -> list[dict[str, Any]]:
    return await _wanted(conn, ("released",), series_id, author_id, deals_only, limit, offset, usenet_only,
                         mam_only and is_admin(request), MAM_COLUMNS if is_admin(request) else "")


@router.get("/api/books/upcoming")
async def books_upcoming(
    bucket: Literal["upcoming", "tba", "all"] = "all",
    series_id: str | None = None,
    author_id: str | None = None,
    limit: int = 100,
    offset: int = 0,
    conn: aiosqlite.Connection = Depends(get_conn),
) -> list[dict[str, Any]]:
    buckets = ("upcoming", "tba") if bucket == "all" else (bucket,)
    return await _wanted(conn, buckets, series_id, author_id, False, limit, offset)


@router.get("/api/books/deals")
async def books_deals(limit: int = 100, offset: int = 0,
                      conn: aiosqlite.Connection = Depends(get_conn)) -> list[dict[str, Any]]:
    """Wanted books that are in Plus or on sale (empty while price checks are shelved)."""
    return await _wanted(conn, ("released",), None, None, True, limit, offset)


async def _wanted(conn: aiosqlite.Connection, buckets: tuple[str, ...], series_id: str | None,
                  author_id: str | None, deals_only: bool, limit: int, offset: int,
                  usenet_only: bool = False, mam_only: bool = False, extra_columns: str = "") -> list[dict[str, Any]]:
    limit, offset = page(limit, offset)
    clauses = [f"m.release_status IN ({','.join('?' for _ in buckets)})"]
    params: list[Any] = list(buckets)
    if series_id:
        clauses.append("m.wanted_series_id = ?")
        params.append(series_id)
    if author_id:
        clauses.append("m.author_id = ?")
        params.append(author_id)
    if deals_only:
        clauses.append("(m.audible_plus = 1 OR m.price_sale IS NOT NULL)")
    if usenet_only:
        clauses.append("EXISTS (SELECT 1 FROM availability_hits h WHERE h.book_id = m.id AND h.source = 'usenet')")
    if mam_only:
        clauses.append("EXISTS (SELECT 1 FROM availability_hits h WHERE h.book_id = m.id AND h.source = 'mam')")
    order = "m.author_name, m.series_title, m.effective_sequence" if buckets == ("released",) \
        else "m.release_date, m.author_name"
    return await fetch_all(
        conn,
        f"""
        SELECT {WANTED_COLUMNS}{extra_columns}, m.series_title, m.author_name, m.all_series
        FROM v_missing_books m JOIN books b ON b.id = m.id
        WHERE {' AND '.join(clauses)}
        ORDER BY {order} LIMIT ? OFFSET ?
        """,
        (*params, limit, offset),
    )


@router.get("/api/books/{book_id}/date-history")
async def date_history(book_id: str, conn: aiosqlite.Connection = Depends(get_conn)) -> dict[str, Any]:
    book = await require_row(conn, "books", book_id)
    history = await fetch_all(
        conn, "SELECT old_date, new_date, source_provider, changed_at FROM release_date_history "
              "WHERE book_id = ? ORDER BY changed_at, id", (book_id,))
    return {"book_id": book_id, "title": book["title"], "release_date": book["release_date"],
            "slip_count": sum(1 for h in history if h["old_date"] is not None), "history": history}


_GUARDED = ("ownership_status", "match_confidence")


async def _set_book(conn: aiosqlite.Connection, actor: Actor, book: dict[str, Any], changes: dict[str, Any]) -> None:
    """Apply ``changes`` to a book the route already checked. The row is read again under the
    write lock: if a sync changed its status since the check, the request gets 409, not a lost
    update."""
    async with get_write_lock():
        current = await fetch_one(conn, "SELECT * FROM books WHERE id = ?", (book["id"],))
        if current is None:
            raise HTTPException(status.HTTP_404_NOT_FOUND, "book not found")
        if any(current[k] != book[k] for k in _GUARDED):
            raise HTTPException(status.HTTP_409_CONFLICT, "the book changed while you were looking; reload")
        if await audit_changes(conn, actor, "book", book["id"], current, changes):
            cols = ", ".join(f"{k} = ?" for k in changes)
            await conn.execute(f"UPDATE books SET {cols} WHERE id = ?", (*changes.values(), book["id"]))
            await refresh_edition_coverage(conn)
        await conn.commit()


@router.post("/api/books/{book_id}/pending-ingest")
async def mark_acquiring(book_id: str, actor: Actor = Depends(require_actor),
                         conn: aiosqlite.Connection = Depends(get_conn)) -> dict[str, Any]:
    """Mark Acquiring: hidden from Missing for 24h while the download reaches ABS."""
    book = await require_row(conn, "books", book_id)
    if book["ownership_status"] not in ("missing", "pending_ingest"):
        raise HTTPException(status.HTTP_409_CONFLICT, f"book is {book['ownership_status']}")
    now = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S")
    await _set_book(conn, actor, book, {"ownership_status": "pending_ingest", "pending_ingest_at": now})
    return {"id": book_id, "ownership_status": "pending_ingest"}


@router.delete("/api/books/{book_id}/pending-ingest")
async def unmark_acquiring(book_id: str, actor: Actor = Depends(require_actor),
                           conn: aiosqlite.Connection = Depends(get_conn)) -> dict[str, Any]:
    book = await require_row(conn, "books", book_id)
    if book["ownership_status"] != "pending_ingest":
        raise HTTPException(status.HTTP_409_CONFLICT, f"book is {book['ownership_status']}")
    await _set_book(conn, actor, book, {"ownership_status": "missing", "pending_ingest_at": None})
    return {"id": book_id, "ownership_status": "missing"}


class IgnoreIn(BaseModel):
    ignored: bool = True


@router.post("/api/books/{book_id}/ignore")
async def ignore_book(book_id: str, body: IgnoreIn, actor: Actor = Depends(require_actor),
                      conn: aiosqlite.Connection = Depends(get_conn)) -> dict[str, Any]:
    book = await require_row(conn, "books", book_id)
    allowed_from = ("missing", "pending_ingest") if body.ignored else ("ignored",)
    if book["ownership_status"] not in allowed_from:
        raise HTTPException(status.HTTP_409_CONFLICT, f"book is {book['ownership_status']}")
    new_status = "ignored" if body.ignored else "missing"
    await _set_book(conn, actor, book, {"ownership_status": new_status})
    return {"id": book_id, "ownership_status": new_status}


class ReviewIn(BaseModel):
    decision: Literal["wanted", "owned", "ignore"]


@router.get("/api/books/needs-review")
async def books_needs_review(conn: aiosqlite.Connection = Depends(get_conn)) -> list[dict[str, Any]]:
    """Missing books waiting for a decision, each with the owned books at the same position in the
    same series (``owned_here``): what the matcher was unsure about."""
    books = await fetch_all(
        conn,
        """
        SELECT b.id, b.title, b.sequence, b.series_id, s.title AS series_title, b.author_id,
               a.name AS author_name, b.asin, b.edition_type, b.is_omnibus, b.release_date,
               b.cover_path IS NOT NULL AS has_cover,
               (SELECT group_concat(n.name, ', ') FROM book_narrators bn JOIN narrators n ON n.id = bn.narrator_id
                 WHERE bn.book_id = b.id) AS narrators
        FROM books b JOIN authors a ON a.id = b.author_id LEFT JOIN series s ON s.id = b.series_id
        WHERE b.match_confidence = 'needs_review' AND b.ownership_status = 'missing'
        ORDER BY a.name, s.title, b.sequence_num, b.title LIMIT 500
        """,
    )
    owned = await fetch_all(
        conn,
        """
        SELECT DISTINCT r.id AS review_id, o.id, o.title, o.asin, o.edition_type, o.is_omnibus,
               o.cover_path IS NOT NULL AS has_cover,
               (SELECT group_concat(n.name, ', ') FROM book_narrators bn JOIN narrators n ON n.id = bn.narrator_id
                 WHERE bn.book_id = o.id) AS narrators
        FROM books r
        JOIN book_series rs ON rs.book_id = r.id
        JOIN book_series os ON os.series_id = rs.series_id AND os.sequence_num = rs.sequence_num
        JOIN books o ON o.id = os.book_id AND o.id <> r.id
        WHERE r.match_confidence = 'needs_review' AND r.ownership_status = 'missing'
          AND o.ownership_status IN ('owned', 'owned_via_omnibus')
        ORDER BY o.title
        """,
    )
    by_review: dict[str, list[dict[str, Any]]] = {}
    for row in owned:
        by_review.setdefault(row.pop("review_id"), []).append(row)
    return [{**b, "owned_here": by_review.get(b["id"], [])} for b in books]


@router.post("/api/books/{book_id}/review")
async def review_book(book_id: str, body: ReviewIn, actor: Actor = Depends(require_actor),
                      conn: aiosqlite.Connection = Depends(get_conn)) -> dict[str, Any]:
    """Settle a Needs review row: a real missing book, one the family owns, or not wanted."""
    book = await require_row(conn, "books", book_id)
    if book["match_confidence"] != "needs_review":
        raise HTTPException(status.HTTP_409_CONFLICT, "book is not waiting for review")
    changes: dict[str, Any] = {"match_confidence": "exact"}
    if body.decision == "owned":
        changes["ownership_status"] = "owned"
        changes["release_status"] = "released"
    elif body.decision == "ignore":
        changes["ownership_status"] = "ignored"
    await _set_book(conn, actor, book, changes)
    return {"id": book_id, **changes}


class SequenceIn(BaseModel):
    manual_sequence: float | None = Field(None, ge=0, le=10000)


@router.put("/api/books/{book_id}/sequence")
async def book_sequence(book_id: str, body: SequenceIn, actor: Actor = Depends(require_actor),
                        conn: aiosqlite.Connection = Depends(get_conn)) -> dict[str, Any]:
    """Field lock for a book's position (overrides provider sequences)."""
    book = await require_row(conn, "books", book_id)
    try:
        await _set_book(conn, actor, book, {"manual_sequence": body.manual_sequence})
    except aiosqlite.IntegrityError as exc:
        raise HTTPException(status.HTTP_409_CONFLICT, "another book already has that position and title") from exc
    return {"id": book_id, "manual_sequence": body.manual_sequence}


class BoxRangeIn(BaseModel):
    """The first and last book a box set holds; both empty goes back to working it out."""
    start: float | None = Field(None, ge=0, le=10000)
    end: float | None = Field(None, ge=0, le=10000)


@router.put("/api/books/{book_id}/box-range")
async def book_box_range(book_id: str, body: BoxRangeIn, request: Request, actor: Actor = Depends(require_actor),
                         conn: aiosqlite.Connection = Depends(get_conn)) -> dict[str, Any]:
    """Say which books of its series a box set holds, when its title and number don't. The books in
    it then count as owned while the set is; the syncs leave a range set here alone."""
    if (body.start is None) != (body.end is None) or (body.start is not None and body.end < body.start):
        raise HTTPException(422, "give the first and the last book number, lowest first")
    book = await require_row(conn, "books", book_id)
    if book["series_id"] is None:
        raise HTTPException(status.HTTP_409_CONFLICT, "this book is in no series")
    if body.start is None:
        _, is_range, start, end = parse_sequence(book["sequence"])
        changes = {"is_omnibus": int(is_range), "omnibus_start": start, "omnibus_end": end, "omnibus_locked": 0}
    else:
        changes = {"is_omnibus": 1, "omnibus_start": body.start, "omnibus_end": body.end, "omnibus_locked": 1}
    async with get_write_lock():
        current = await require_row(conn, "books", book_id)
        if await audit_changes(conn, actor, "book", book_id, current, changes):
            cols = ", ".join(f"{k} = ?" for k in changes)
            await conn.execute(f"UPDATE books SET {cols} WHERE id = ?", (*changes.values(), book_id))
            if not changes["omnibus_locked"] and not boxes_are_volumes(await series_entries(conn, book["series_id"])):
                await mark_title_box_sets(conn, book["series_id"])  # what the title says counts again
            places = await fetch_all(conn, "SELECT series_id FROM book_series WHERE book_id = ?", (book_id,))
            for place in places:
                await release_uncovered_volumes(conn, place["series_id"])
                await apply_omnibus_ownership(conn, place["series_id"])
            await refresh_edition_coverage(conn)
        await conn.commit()
    if not changes["omnibus_locked"]:
        _sync_series_now(request, await current_settings(request, conn), book["series_id"])  # the range Audible lists
    return {"id": book_id, **changes}


def _sync_series_now(request: Request, cfg: Settings, series_id: str) -> None:
    """One-series catalog sync in the background, instead of waiting for the nightly run."""
    task = asyncio.create_task(sync_catalog(db_path=cfg.db_path, settings=cfg, transport=request.app.state.transport,
                                            series_ids=[series_id], today=local_today(cfg)))
    background: set[asyncio.Task[Any]] = request.app.state.background
    background.add(task)
    task.add_done_callback(background.discard)
    task.add_done_callback(_log_task_failure)


_UUID_RE = re.compile(r"^[0-9a-fA-F-]{36}$")


@router.get("/api/covers/{book_id}")
async def cover(book_id: str, request: Request, conn: aiosqlite.Connection = Depends(get_conn)) -> FileResponse:
    if not _UUID_RE.match(book_id):
        raise HTTPException(status.HTTP_404_NOT_FOUND)
    row = await fetch_one(conn, "SELECT cover_path FROM books WHERE id = ?", (book_id,))
    covers_dir = base_settings(request).covers_dir.resolve()
    path = Path(row["cover_path"]).resolve() if row and row["cover_path"] else None
    if path is None or path.parent != covers_dir or not path.is_file():
        raise HTTPException(status.HTTP_404_NOT_FOUND)
    return FileResponse(path, media_type="image/jpeg", headers={"Cache-Control": "public, max-age=604800"})


# -- narrators ----------------------------------------------------------------------------------


@router.get("/api/narrators")
async def narrators(q: str | None = None, followed: bool | None = None, limit: int = 50, offset: int = 0,
                    conn: aiosqlite.Connection = Depends(get_conn)) -> list[dict[str, Any]]:
    limit, offset = page(limit, offset)
    clauses, params = [], []
    if q:
        clauses.append("n.normalized_name LIKE ?")
        params.append(f"%{normalize_text(q)}%")
    if followed is not None:
        clauses.append("n.followed = ?")
        params.append(1 if followed else 0)
    where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
    return await fetch_all(
        conn,
        f"""
        SELECT n.id, n.name, n.followed, n.last_scanned_at,
               (SELECT count(*) FROM book_narrators bn JOIN books b ON b.id = bn.book_id
                 WHERE bn.narrator_id = n.id AND b.ownership_status IN ('owned', 'owned_via_omnibus')) AS owned_count,
               (SELECT count(*) FROM book_narrators bn WHERE bn.narrator_id = n.id) AS book_count
        FROM narrators n {where}
        ORDER BY n.followed DESC, owned_count DESC, n.name LIMIT ? OFFSET ?
        """,
        (*params, limit, offset),
    )


class FollowIn(BaseModel):
    followed: bool = True


@router.post("/api/narrators/{narrator_id}/follow")
async def follow_narrator(narrator_id: str, body: FollowIn, actor: Actor = Depends(require_actor),
                          conn: aiosqlite.Connection = Depends(get_conn)) -> dict[str, Any]:
    narrator = await require_row(conn, "narrators", narrator_id)
    async with get_write_lock():
        if await audit_changes(conn, actor, "narrator", narrator_id, narrator, {"followed": int(body.followed)}):
            await conn.execute("UPDATE narrators SET followed = ? WHERE id = ?", (int(body.followed), narrator_id))
        await conn.commit()
    return {"id": narrator_id, "followed": body.followed}


@router.get("/api/narrators/releases")
async def narrator_releases(limit: int = 50, conn: aiosqlite.Connection = Depends(get_conn)) -> list[dict[str, Any]]:
    """From Followed Narrators: unowned titles by followed narrators, newest and upcoming first."""
    return await fetch_all(
        conn,
        f"""
        SELECT DISTINCT {BOOK_COLUMNS}, a.name AS author_name, s.title AS series_title
        FROM books b
        JOIN book_narrators bn ON bn.book_id = b.id
        JOIN narrators n ON n.id = bn.narrator_id AND n.followed = 1
        JOIN authors a ON a.id = b.author_id
        LEFT JOIN series s ON s.id = b.series_id
        WHERE b.ownership_status = 'missing' AND b.match_confidence <> 'needs_review' AND b.is_omnibus = 0
          AND b.covered_by_edition = 0
          AND (b.release_date IS NULL OR b.release_date >= date('now', '-90 days'))
        ORDER BY b.release_date DESC LIMIT ?
        """,
        (max(1, min(limit, 200)),),
    )


# -- followed authors ---------------------------------------------------------------------------


@router.get("/api/authors/followed")
async def followed_authors(conn: aiosqlite.Connection = Depends(get_conn)) -> list[dict[str, Any]]:
    """Authors whose new books and series are picked up by discovery."""
    return await fetch_all(
        conn,
        """
        SELECT a.id, a.name,
               (SELECT count(*) FROM series s WHERE s.author_id = a.id AND s.tracking_mode <> 'ignored') AS series_count,
               (SELECT count(*) FROM books b WHERE b.author_id = a.id
                  AND b.ownership_status IN ('owned', 'owned_via_omnibus')) AS owned_count,
               NOT EXISTS (SELECT 1 FROM books b WHERE b.author_id = a.id)
                 AND NOT EXISTS (SELECT 1 FROM series s WHERE s.author_id = a.id) AS empty
        FROM authors a WHERE a.watch_new_series = 1 AND a.ignored = 0
        ORDER BY a.name COLLATE NOCASE
        """,
    )


@router.get("/api/authors/releases")
async def author_releases(limit: int = 50, conn: aiosqlite.Connection = Depends(get_conn)) -> list[dict[str, Any]]:
    """From Followed Authors: unowned recent and upcoming books by followed authors, in a series
    or not (a book with no series yet, like an announced standalone, is only listed here). A book
    whose main series is ignored is listed under another series of it that is tracked."""
    columns = BOOK_COLUMNS.replace("b.sequence, b.series_id,",
                                   "COALESCE(bs.sequence, b.sequence) AS sequence, s.id AS series_id,", 1)
    return await fetch_all(
        conn,
        f"""
        SELECT {columns}, a.name AS author_name, s.title AS series_title
        FROM books b
        JOIN authors a ON a.id = b.author_id AND a.watch_new_series = 1 AND a.ignored = 0
        LEFT JOIN book_series bs ON bs.book_id = b.id AND bs.series_id = (
            SELECT m.series_id FROM book_series m JOIN series ms ON ms.id = m.series_id WHERE m.book_id = b.id
            ORDER BY ms.tracking_mode = 'ignored', m.is_primary DESC, m.created_at, m.series_id LIMIT 1)
        LEFT JOIN series s ON s.id = bs.series_id
        WHERE b.ownership_status = 'missing' AND b.match_confidence <> 'needs_review' AND b.is_omnibus = 0
          AND b.covered_by_edition = 0 AND b.edition_type = 'standard'
          AND (s.id IS NULL OR s.tracking_mode <> 'ignored')
          AND (b.release_date IS NULL OR b.release_date >= date('now', '-90 days'))
        ORDER BY b.release_date IS NULL, b.release_date DESC LIMIT ?
        """,
        (max(1, min(limit, 200)),),
    )


@router.get("/api/authors/{author_id}")
async def get_author(author_id: str, conn: aiosqlite.Connection = Depends(get_conn)) -> dict[str, Any]:
    """Author page: every series (with counts and tracking mode) and every book, series or not.

    Books come with their primary series; the UI groups them under it. Books with no series
    (standalones, or announced books Audible has not put in a series yet) have series_id NULL."""
    author = await fetch_one(
        conn, "SELECT id, name, watch_new_series, ignored, aliases_json FROM authors WHERE id = ?", (author_id,))
    if author is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "author not found")
    author["aliases"] = json.loads(author.pop("aliases_json") or "[]")
    author["series"] = await fetch_all(
        conn,
        f"""
        SELECT s.id, s.title, s.tracking_mode, s.edition_preference, s.is_completed, s.last_synced_at,
               (SELECT count(*) FROM book_series bs JOIN books b ON b.id = bs.book_id
                 WHERE bs.series_id = s.id AND b.ownership_status IN ('owned', 'owned_via_omnibus')) AS owned_count,
               COALESCE(wc.missing_count, 0) AS missing_count, COALESCE(wc.upcoming_count, 0) AS upcoming_count
        FROM series s
        {WANTED_COUNTS}
        WHERE s.author_id = ?
        ORDER BY s.tracking_mode = 'ignored', s.title COLLATE NOCASE
        """,
        (author_id,),
    )
    author["books"] = await fetch_all(
        conn,
        f"""
        SELECT {BOOK_COLUMNS}, a.name AS author_name, s.title AS series_title,
               b.id IN (SELECT id FROM v_missing_books) AS wanted
        FROM books b JOIN authors a ON a.id = b.author_id
        LEFT JOIN series s ON s.id = b.series_id
        WHERE b.author_id = ? AND b.ownership_status <> 'ignored'
        ORDER BY b.sequence_num IS NULL, b.sequence_num, b.release_date, b.title
        LIMIT 2000
        """,
        (author_id,),
    )
    return author


# -- watchlist & upstream search ----------------------------------------------------------------


class WatchAuthorIn(BaseModel):
    name: str = Field(min_length=1, max_length=200)
    watch_new_series: bool = True
    as_typed: bool = False  # skip the spelling check: the name was picked from Audible or confirmed


class WatchSeriesIn(BaseModel):
    title: str = Field(min_length=1, max_length=300)
    author: str = Field(min_length=1, max_length=200)
    audible_series_asin: str | None = Field(None, pattern=r"^[A-Z0-9]{10}$")


@router.post("/api/watchlist/author", status_code=status.HTTP_201_CREATED)
async def watch_author(body: WatchAuthorIn, request: Request, actor: Actor = Depends(require_actor),
                       conn: aiosqlite.Connection = Depends(get_conn)) -> Any:
    """Follow an author by name. A name the tracker has no books for is looked up on Audible first;
    when nobody there is called that, the answer is ``kind: confirm`` with the closest names."""
    name = body.name.strip()
    if not normalize_text(name):
        raise HTTPException(422, "type the author's name")
    if not body.as_typed and not await _author_in_use(conn, name):
        cfg = await current_settings(request, conn)
        known = await fetch_all(conn, "SELECT name FROM authors a WHERE ignored = 0 "
                                      "AND EXISTS (SELECT 1 FROM books b WHERE b.author_id = a.id)")
        audible = AudibleProvider(regions=cfg.audible_regions_list or ["us"], transport=request.app.state.transport)
        try:
            found = await look_up_author(name, [k["name"] for k in known], audible)
        except (ProviderError, httpx.HTTPError):
            return JSONResponse({"kind": "confirm", "name": name, "suggestions": [], "checked": False})
        finally:
            await audible.aclose()
        if found.name is None:
            return JSONResponse({"kind": "confirm", "name": name, "suggestions": found.suggestions, "checked": True})
        name = found.name
    async with get_write_lock():
        author_id = await add_watch_author(conn, name, body.watch_new_series)
        await audit(conn, actor, "author", author_id, "watch_new_series", None, body.watch_new_series)
        await conn.commit()
    author = await require_row(conn, "authors", author_id)
    return {"kind": "author", "author_id": author_id, "name": author["name"]}


async def _author_in_use(conn: aiosqlite.Connection, name: str) -> bool:
    author_id = await resolve_author(conn, name, create=False)
    return author_id is not None and await fetch_one(
        conn, "SELECT 1 FROM books WHERE author_id = ? UNION SELECT 1 FROM series WHERE author_id = ?",
        (author_id, author_id)) is not None


@router.post("/api/watchlist/series", status_code=status.HTTP_201_CREATED)
async def watch_series(body: WatchSeriesIn, actor: Actor = Depends(require_actor),
                       conn: aiosqlite.Connection = Depends(get_conn)) -> dict[str, Any]:
    async with get_write_lock():
        series_id = await add_watch_series(conn, body.title.strip(), body.author.strip(), body.audible_series_asin)
        await audit(conn, actor, "series", series_id, "watchlist", None, body.title.strip())
        await conn.commit()
    return {"series_id": series_id}


def _log_task_failure(task: asyncio.Task[Any]) -> None:
    if not task.cancelled() and task.exception() is not None:
        logger.error("series sync after a pasted link failed", exc_info=task.exception())


class WatchLinkIn(BaseModel):
    link: str = Field(min_length=10, max_length=2000)


@router.post("/api/watchlist/link", status_code=status.HTTP_201_CREATED)
async def watch_link(body: WatchLinkIn, request: Request, actor: Actor = Depends(require_actor),
                     conn: aiosqlite.Connection = Depends(get_conn)) -> Any:
    """Track a book from a pasted Audible/Amazon link: its series, or the book alone if it has none."""
    try:
        link = parse_link(body.link)
    except LinkError as exc:
        raise HTTPException(422, str(exc)) from exc
    cfg = await current_settings(request, conn)
    audible = AudibleProvider(regions=cfg.audible_regions_list or ["us"], transport=request.app.state.transport)
    try:
        # Outside the write lock: these are network calls.
        book, sure = await resolve_link(link, audible, cfg.HARDCOVER_API_KEY, request.app.state.transport)
    except LinkError as exc:
        raise HTTPException(422, str(exc)) from exc
    except LookupError as exc:
        raise HTTPException(status.HTTP_404_NOT_FOUND, str(exc)) from exc
    except (ProviderError, httpx.HTTPError) as exc:
        raise HTTPException(status.HTTP_502_BAD_GATEWAY, f"{getattr(exc, 'provider', 'Lookup').title()} lookup failed; "
                            "try again later") from exc
    finally:
        await audible.aclose()
    if book is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, NOT_ON_AUDIBLE if link.kind == "asin" else NOT_FOUND_ELSEWHERE)
    asin = book.asin or link.value
    if not sure:
        # Matched by title alone: show it and let the user confirm (the UI re-sends the ASIN).
        return JSONResponse({"kind": "confirm", "asin": asin, "title": book.title, "authors": book.authors,
                             "series_title": book.primary_series.name if book.primary_series else None})
    async with get_write_lock():
        try:
            found = await watch_book(conn, book, local_today(cfg))
        except LookupError as exc:
            await conn.rollback()
            raise HTTPException(status.HTTP_404_NOT_FOUND, str(exc)) from exc
        await audit(conn, actor, "series" if found.kind == "series" else "book",
                    found.series_id or found.book_id or asin, "watch_link", None, asin)
        await conn.commit()
    if found.kind == "series" and found.series_id:
        # Fill the series in now (one-series catalog sync) instead of at the nightly run.
        _sync_series_now(request, cfg, found.series_id)
    return {"asin": asin, **asdict(found)}


class WatchBookIn(BaseModel):
    watched: bool


@router.put("/api/books/{book_id}/watch")
async def watch_one_book(book_id: str, body: WatchBookIn, actor: Actor = Depends(require_actor),
                         conn: aiosqlite.Connection = Depends(get_conn)) -> dict[str, Any]:
    """Watch or stop watching a book that is in no series (a series book follows its series)."""
    book = await require_row(conn, "books", book_id)
    if book["series_id"] is not None:
        raise HTTPException(status.HTTP_409_CONFLICT, "this book is in a series; track the series instead")
    async with get_write_lock():
        if await audit_changes(conn, actor, "book", book_id, book, {"watched": int(body.watched)}):
            await conn.execute("UPDATE books SET watched = ? WHERE id = ?", (int(body.watched), book_id))
        await conn.commit()
    return {"id": book_id, "watched": body.watched}


@router.get("/api/upstream/search")
async def upstream_search(request: Request, q: str = Query(min_length=2, max_length=200), author: str | None = None,
                          conn: aiosqlite.Connection = Depends(get_conn)) -> list[dict[str, Any]]:
    """Audible catalog search for the watchlist dialog, marked with what is already owned."""
    cfg = await current_settings(request, conn)
    audible = AudibleProvider(regions=cfg.audible_regions_list or ["us"], transport=request.app.state.transport)
    try:
        hits = await audible.search(keywords=q, author=author, page_size=20)
    except (ProviderError, httpx.HTTPError) as exc:
        raise HTTPException(status.HTTP_502_BAD_GATEWAY, "Audible search failed; try again later") from exc
    finally:
        await audible.aclose()
    hits = [h for h in hits if not is_placeholder(h)]
    asins = [h.asin for h in hits if h.asin]
    owned: set[str] = set()
    if asins:
        rows = await fetch_all(
            conn, f"SELECT asin FROM books WHERE asin IN ({','.join('?' for _ in asins)}) "
                  "AND ownership_status IN ('owned', 'owned_via_omnibus')", tuple(asins))
        owned = {r["asin"] for r in rows}
    return [
        {"asin": h.asin, "title": h.title, "subtitle": h.subtitle, "authors": h.authors, "narrators": h.narrators,
         "release_date": h.release_date, "owned": h.asin in owned,
         "series": [{"name": s.name, "sequence": s.sequence, "asin": s.provider_series_id} for s in h.series]}
        for h in hits
    ]
