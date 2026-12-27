"""Removal list (December 20, 2026): books and series people no longer want on the server.

Anyone signed in marks an owned book, or a whole series, as no longer wanted. Everyone sees the
list and can say "I still want this". Only ABS admins act on it: Keep, Removed (deleted by hand),
or Delete from server (ABS ``DELETE /api/items/:id?hard=1``, which deletes the files).

* A removed book becomes ``ignored`` so it never shows on Missing; a removed series stops being
  tracked (``tracking_mode = 'ignored'``), with its missing and upcoming books.
* The ABS sync notices library items that are gone (:func:`apply_vanished_items`). A book on an
  open or removed request becomes ``ignored`` (and the request closes as removed once all of its
  items are gone); any other book goes back to ``missing``. An ignored book that is in the
  library again (added back later) becomes ``owned``. Before this, a book deleted from ABS
  stayed ``owned`` forever.
* Every ABS user's listening progress is read with the server's admin token
  (:func:`refresh_user_progress`), so the list can warn when someone else is listening to a book
  or its series.
"""

from __future__ import annotations

import json
import logging
import time
from typing import Any

import aiosqlite
import httpx

from backend.audit import audit
from backend.config import Settings
from backend.db import get_write_lock
from backend.matcher import release_uncovered_volumes

logger = logging.getLogger(__name__)

OWNED = ("owned", "owned_via_omnibus")
RECENT_DAYS = 60                 # "listened recently" for the warning
PROGRESS_MAX_AGE_SECONDS = 600   # the list refreshes listening from ABS at most every 10 minutes
PROGRESS_RETRY_SECONDS = 120     # after a failed read, the list shows the old rows for 2 minutes
# The sync leaves books alone when more than this share of the library vanished at once (an ABS
# scan glitch, a library mount that dropped); deletes made from the tracker are applied directly.
VANISH_GUARD_MIN = 20
VANISH_GUARD_SHARE = 0.25

_last_progress_refresh = 0.0
_last_progress_failure = 0.0


# -- what a request covers ---------------------------------------------------------------------------


async def covered_items(conn: aiosqlite.Connection, req: dict[str, Any]) -> list[dict[str, Any]]:
    """The library items on the server a request covers now: the book's item, or every owned item
    of the series (each item once, even when an omnibus covers several books)."""
    if req["kind"] == "book":
        where, params = "b.id = ?", (req["book_id"],)
        order_series = "b.series_id"
    else:
        # Listed in the order of the marked series, also for books whose main series is another.
        where, params = "b.id IN (SELECT book_id FROM book_series WHERE series_id = ?)", (req["series_id"],)
        order_series = "?"
        params = (req["series_id"], *params)
    cursor = await conn.execute(
        f"""
        SELECT b.abs_item_id, COALESCE(oi.title, min(b.title)) AS title, oi.rel_path, oi.size_bytes,
               min(COALESCE(bs.sequence_num, 1e9)) AS pos
        FROM books b
        LEFT JOIN owned_items oi ON oi.abs_item_id = b.abs_item_id
        LEFT JOIN book_series bs ON bs.book_id = b.id AND bs.series_id = {order_series}
        WHERE {where} AND b.ownership_status IN ('owned', 'owned_via_omnibus') AND b.abs_item_id IS NOT NULL
        GROUP BY b.abs_item_id
        ORDER BY pos, oi.title
        """,
        params,
    )
    rows = [dict(r) for r in await cursor.fetchall()]
    await cursor.close()
    for r in rows:
        r.pop("pos", None)
    return rows


def frozen_items(req: dict[str, Any]) -> list[dict[str, Any]]:
    try:
        items = json.loads(req.get("items_json") or "[]")
    except ValueError:
        return []
    return items if isinstance(items, list) else []


# -- listening ----------------------------------------------------------------------------------------


async def fetch_user_progress(client: httpx.AsyncClient, cfg: Settings) -> list[tuple[Any, ...]] | None:
    """Every active ABS user's media progress, or None when ABS refused or failed."""
    headers = {"Authorization": f"Bearer {cfg.ABS_API_TOKEN}"}
    try:
        resp = await client.get(f"{cfg.ABS_URL}/api/users", headers=headers)
        resp.raise_for_status()
        users = resp.json().get("users") or []
        rows: list[tuple[Any, ...]] = []
        for user in users:
            if not isinstance(user, dict) or not user.get("id") or user.get("isActive") is False:
                continue
            detail = await client.get(f"{cfg.ABS_URL}/api/users/{user['id']}", headers=headers)
            detail.raise_for_status()
            body = detail.json()
            for mp in body.get("mediaProgress") or []:
                if not isinstance(mp, dict) or not mp.get("libraryItemId") or mp.get("episodeId"):
                    continue
                progress = mp.get("progress")
                rows.append((
                    str(user["id"]), str(user.get("username") or body.get("username") or "?"),
                    str(mp["libraryItemId"]),
                    float(progress) if isinstance(progress, (int, float)) else 0.0,
                    1 if mp.get("isFinished") else 0,
                    mp.get("lastUpdate") if isinstance(mp.get("lastUpdate"), int) else None,
                ))
        return rows
    except (httpx.HTTPError, ValueError, AttributeError) as exc:
        logger.warning("could not read ABS users' listening progress: %s", exc)
        return None


async def store_user_progress(conn: aiosqlite.Connection, rows: list[tuple[Any, ...]]) -> None:
    global _last_progress_refresh
    await conn.execute("DELETE FROM abs_user_progress")
    await conn.executemany(
        "INSERT OR REPLACE INTO abs_user_progress (abs_user_id, username, abs_item_id, progress, is_finished, "
        "last_update) VALUES (?, ?, ?, ?, ?, ?)",
        rows,
    )
    _last_progress_refresh = time.monotonic()


async def refresh_user_progress(conn: aiosqlite.Connection, cfg: Settings, *, force: bool = False,
                                transport: httpx.AsyncBaseTransport | None = None) -> bool:
    """Re-read listening from ABS unless it was read in the last 10 minutes, and commit it. Takes
    the write lock only to store. Returns False when ABS couldn't be read (the old rows stay)."""
    if not cfg.has_abs_credentials:
        return False
    global _last_progress_failure
    now = time.monotonic()
    if not force and _last_progress_refresh and now - _last_progress_refresh < PROGRESS_MAX_AGE_SECONDS:
        return True
    # ABS down: don't make every page load wait for another timeout.
    if not force and _last_progress_failure and now - _last_progress_failure < PROGRESS_RETRY_SECONDS:
        return False
    kwargs: dict[str, Any] = {"timeout": 8.0}
    if transport is not None:
        kwargs["transport"] = transport
    async with httpx.AsyncClient(**kwargs) as client:
        rows = await fetch_user_progress(client, cfg)
    if rows is None:
        _last_progress_failure = time.monotonic()
        return False
    async with get_write_lock():
        await store_user_progress(conn, rows)
        await conn.commit()
    return True


async def listening_for(conn: aiosqlite.Connection, req: dict[str, Any], item_ids: list[str]) -> list[dict[str, Any]]:
    """Who has listened to the request's items, or recently to another book of the same series.
    One row per user and book, newest first."""
    series_ids: list[str] = []
    if req["kind"] == "series":
        series_ids = [req["series_id"]]
    else:
        cursor = await conn.execute("SELECT series_id FROM book_series WHERE book_id = ?", (req["book_id"],))
        series_ids = [r["series_id"] for r in await cursor.fetchall()]
        await cursor.close()
    cutoff = int((time.time() - RECENT_DAYS * 86400) * 1000)
    marks = ",".join("?" * len(item_ids)) or "NULL"
    smarks = ",".join("?" * len(series_ids)) or "NULL"
    cursor = await conn.execute(
        f"""
        SELECT p.username, p.abs_item_id, p.progress, p.is_finished, p.last_update,
               COALESCE(b.title, oi.title) AS title,
               p.abs_item_id IN ({marks}) AS on_request
        FROM abs_user_progress p
        LEFT JOIN owned_items oi ON oi.abs_item_id = p.abs_item_id
        LEFT JOIN books b ON b.abs_item_id = p.abs_item_id
        WHERE (p.progress > 0 OR p.is_finished = 1)
          AND (p.abs_item_id IN ({marks})
               OR (p.last_update >= ? AND b.id IN (SELECT book_id FROM book_series WHERE series_id IN ({smarks}))))
        GROUP BY p.abs_user_id, p.abs_item_id
        ORDER BY p.last_update DESC
        """,
        (*item_ids, *item_ids, cutoff, *series_ids),
    )
    rows = [dict(r) for r in await cursor.fetchall()]
    await cursor.close()
    for r in rows:
        r["on_request"] = bool(r["on_request"])
        r["is_finished"] = bool(r["is_finished"])
        r["recent"] = (r["last_update"] or 0) >= cutoff
        r["in_progress"] = not r["is_finished"] and r["progress"] > 0
    return rows


# -- applying a removal -----------------------------------------------------------------------------


async def mark_items_gone(conn: aiosqlite.Connection, item_ids: list[str], removed: bool) -> int:
    """Books on these (now deleted) library items lose their ABS link: ``ignored`` when they were
    removed on purpose, else ``missing``. Volumes owned only through a box set among them follow it.
    Returns the library books changed. The caller holds the write lock."""
    if not item_ids:
        return 0
    marks = ",".join("?" * len(item_ids))
    status = "ignored" if removed else "missing"
    cursor = await conn.execute(
        f"SELECT DISTINCT bs.series_id FROM books b JOIN book_series bs ON bs.book_id = b.id "
        f"WHERE b.is_omnibus = 1 AND b.abs_item_id IN ({marks})", item_ids)
    box_series = [r["series_id"] for r in await cursor.fetchall()]
    await cursor.close()
    for series_id in box_series:
        # Books no set held any more before this one went are missing, not part of this decision.
        await release_uncovered_volumes(conn, series_id)
    cursor = await conn.execute(
        f"UPDATE books SET ownership_status = ?, abs_item_id = NULL, pending_ingest_at = NULL "
        f"WHERE abs_item_id IN ({marks}) AND ownership_status IN ('owned', 'owned_via_omnibus')",
        (status, *item_ids),
    )
    changed = cursor.rowcount
    await cursor.close()
    for series_id in box_series:
        await release_uncovered_volumes(conn, series_id, status)
    await conn.execute(f"DELETE FROM owned_items WHERE abs_item_id IN ({marks})", item_ids)
    return changed


async def close_as_removed(conn: aiosqlite.Connection, req: dict[str, Any], actor: str,
                           items: list[dict[str, Any]]) -> None:
    """Record the request as removed; a series stops being tracked."""
    await conn.execute(
        "UPDATE removal_requests SET status = 'removed', decided_by = ?, decided_at = CURRENT_TIMESTAMP, "
        "items_json = ? WHERE id = ?",
        (actor, json.dumps([{k: i.get(k) for k in ("abs_item_id", "title", "size_bytes")} for i in items]), req["id"]),
    )
    if req["kind"] == "series":
        cursor = await conn.execute("SELECT tracking_mode FROM series WHERE id = ?", (req["series_id"],))
        row = await cursor.fetchone()
        await cursor.close()
        if row is not None and row["tracking_mode"] != "ignored":
            await audit(conn, actor, "series", req["series_id"], "tracking_mode", row["tracking_mode"], "ignored")
            await conn.execute("UPDATE series SET tracking_mode = 'ignored', updated_at = CURRENT_TIMESTAMP "
                               "WHERE id = ?", (req["series_id"],))


async def open_request_items(conn: aiosqlite.Connection) -> list[tuple[dict[str, Any], list[dict[str, Any]]]]:
    """Every open request with the items it covers now (snapshot before items are marked gone)."""
    cursor = await conn.execute("SELECT * FROM removal_requests WHERE status = 'open'")
    reqs = [dict(r) for r in await cursor.fetchall()]
    await cursor.close()
    return [(r, await covered_items(conn, r)) for r in reqs]


async def close_emptied(conn: aiosqlite.Connection, before: list[tuple[dict[str, Any], list[dict[str, Any]]]],
                        actor: str) -> int:
    """Close as removed every open request that covered items before and covers none now: its
    items were deleted, also when another request (a series holding a marked book) deleted them."""
    closed = 0
    for req, items in before:
        if items and not await covered_items(conn, req):
            current = await conn.execute("SELECT status FROM removal_requests WHERE id = ?", (req["id"],))
            row = await current.fetchone()
            await current.close()
            if row is not None and row["status"] == "open":
                await close_as_removed(conn, req, actor, items)
                closed += 1
    return closed


async def removal_item_ids(conn: aiosqlite.Connection) -> set[str]:
    """Library items on an open request, or that one decided as removed covered at the time. A book
    added again since then is a new item, and the old decision doesn't apply to it."""
    cursor = await conn.execute("SELECT * FROM removal_requests WHERE status IN ('open', 'removed')")
    reqs = [dict(r) for r in await cursor.fetchall()]
    await cursor.close()
    ids: set[str] = set()
    for req in reqs:
        if req["status"] == "open":
            ids.update(i["abs_item_id"] for i in await covered_items(conn, req))
        ids.update(str(i.get("abs_item_id")) for i in frozen_items(req) if i.get("abs_item_id"))
    return ids


async def apply_vanished_items(conn: aiosqlite.Connection, live_ids: set[str]) -> dict[str, int]:
    """After an ABS sync: owned books whose library item is no longer in ABS (``live_ids``). Called
    under the write lock; the books still name the item until :func:`mark_items_gone`."""
    cursor = await conn.execute(
        "SELECT DISTINCT abs_item_id FROM books WHERE abs_item_id IS NOT NULL "
        "AND ownership_status IN ('owned', 'owned_via_omnibus')")
    linked = {r["abs_item_id"] for r in await cursor.fetchall()}
    await cursor.close()
    gone = sorted(linked - live_ids)
    if not gone:
        return {"removed": 0, "missing": 0}
    if not live_ids or (len(gone) > VANISH_GUARD_MIN and len(gone) > VANISH_GUARD_SHARE * len(live_ids)):
        logger.warning("%d library items vanished from ABS at once; leaving their books as owned this sync",
                       len(gone))
        return {"removed": 0, "missing": 0, "skipped": len(gone)}

    # Requests that covered these items, read before the books lose their link.
    before = await open_request_items(conn)
    wanted_gone = (await removal_item_ids(conn)) & set(gone)
    other_gone = [i for i in gone if i not in wanted_gone]

    removed = await mark_items_gone(conn, sorted(wanted_gone), removed=True)
    missing = await mark_items_gone(conn, other_gone, removed=False)
    await close_emptied(conn, before, "system")
    return {"removed": removed, "missing": missing}
