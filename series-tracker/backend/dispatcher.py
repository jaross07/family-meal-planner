"""Notification dispatch (PLAN_V3 Step D): delivery-mode routing, quiet hours, digests, retries.

Events are written to ``notifications_log`` by the matcher, scans, health probes and jobs
(``queued`` or ``suppressed``). This module delivers them:

* **Routing.** ``NOTIFY_MODE`` decides which event types go out on their own (instant) and which
  wait for the digest. ``digest`` rows (the first-sync summary, the scheduled digest) are always
  sent on their own.
* **Quiet hours.** Inside ``QUIET_HOURS`` nothing is sent; the 15-minute flush sends what waited
  once the window ends. The scheduled digest is the only exception (it runs when the user chose).
* **Retries.** A failed webhook call backs off 2, 4, 8, 16 minutes; the fifth failure marks the
  row ``failed`` (retry from the UI).
* **Digest.** At ``DIGEST_CRON`` every queued digest-class event is grouped by type into one
  message. Constituents are marked ``sent`` once the digest is delivered; until then they belong
  to that digest and the flush never sends them on their own (even if the mode changes).

The webhook URL carries secrets (ntfy topic, Pushover keys), so it is never logged or stored in
``last_error``.
"""

from __future__ import annotations

import json
import logging
import uuid
from collections import defaultdict
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from datetime import datetime, time, timedelta, timezone
from typing import Any
from urllib.parse import parse_qs, urlsplit
from zoneinfo import ZoneInfo

import aiosqlite
import httpx

from backend.config import Settings
from backend.db import get_write_lock

logger = logging.getLogger(__name__)

MAX_ATTEMPTS = 5
# A new digest row is sent right away by run_digest; the hold keeps the 15-minute flush from
# picking it up (and sending it twice) while that send is still in flight.
DIGEST_SEND_HOLD = timedelta(minutes=10)
BATCH = 100
ALWAYS_INSTANT = {"digest"}
HYBRID_INSTANT = {"released_today", "provider_degraded", "backup_failed"}
ALL_EVENTS = (
    "new_announcement", "date_assigned", "date_changed", "released_today", "narrator_change",
    "narrator_new_release", "new_series_launch", "provider_degraded", "backup_failed",
)

Sender = Callable[[str, str, str], Awaitable[None]]


@dataclass
class DispatchResult:
    sent: int = 0
    failed: int = 0
    retrying: int = 0
    held_for_quiet_hours: bool = False
    errors: list[str] = field(default_factory=list)


def instant_types(mode: str) -> set[str]:
    if mode == "instant":
        return set(ALL_EVENTS) | ALWAYS_INSTANT
    if mode == "digest":
        return set(ALWAYS_INSTANT)
    return HYBRID_INSTANT | ALWAYS_INSTANT


def digest_types(mode: str) -> set[str]:
    return set(ALL_EVENTS) - instant_types(mode)


def parse_quiet_hours(value: str) -> tuple[time, time] | None:
    value = (value or "").strip()
    if not value:
        return None
    start, end = value.split("-", 1)
    return time.fromisoformat(start.strip()), time.fromisoformat(end.strip())


def in_quiet_hours(value: str, local_now: datetime) -> bool:
    window = parse_quiet_hours(value)
    if window is None:
        return False
    start, end = window
    now = local_now.time().replace(second=0, microsecond=0)
    if start == end:
        return False
    if start < end:
        return start <= now < end
    return now >= start or now < end  # wraps midnight (22:00-07:00)


def _utc(now: datetime) -> str:
    return now.astimezone(timezone.utc).strftime("%Y-%m-%d %H:%M:%S")


# -- messages -----------------------------------------------------------------------------------


def _book_label(p: dict[str, Any]) -> str:
    title = p.get("title") or "Unknown title"
    series, seq = p.get("series"), p.get("sequence")
    if series:
        return f"{title} ({series}{' #' + str(seq) if seq else ''})"
    if p.get("author"):
        return f"{title} by {p['author']}"  # a followed author's book outside any series
    return title


def format_event(event_type: str, payload: dict[str, Any]) -> tuple[str, str]:
    """(title, body) for one event."""
    p = payload
    if event_type == "new_announcement":
        when = p.get("release_date") or "date TBA"
        return "New book announced", f"{_book_label(p)}, {when}"
    if event_type == "date_assigned":
        return "Release date set", f"{_book_label(p)}: {p.get('new_date')}"
    if event_type == "date_changed":
        return "Release date changed", f"{_book_label(p)}: {p.get('old_date')} -> {p.get('new_date')}"
    if event_type == "released_today":
        return "Out today", _book_label(p)
    if event_type == "narrator_change":
        return "Narrator change", f"{_book_label(p)} has a different narrator than earlier books"
    if event_type == "narrator_new_release":
        authors = ", ".join(p.get("authors") or [])
        return "New from a followed narrator", f"{p.get('narrator')}: {p.get('title')}{' by ' + authors if authors else ''}"
    if event_type == "new_series_launch":
        return "New series", f"{p.get('author', '')}: {p.get('series') or p.get('title')}".strip(": ")
    if event_type == "provider_degraded":
        return "Book source problem", f"{p.get('provider')} is {p.get('status')}"
    if event_type == "backup_failed":
        return "Backup check failed", p.get("error") or p.get("snapshot_file") or "see Backups"
    if event_type == "digest":
        return digest_message(p)
    return event_type.replace("_", " ").title(), json.dumps(p)[:500]


_DIGEST_HEADINGS = {
    "new_announcement": "New books announced",
    "date_assigned": "Release dates set",
    "date_changed": "Release dates changed",
    "released_today": "Out today",
    "narrator_change": "Narrator changes",
    "narrator_new_release": "From followed narrators",
    "new_series_launch": "New series",
    "provider_degraded": "Book source problems",
    "backup_failed": "Backup problems",
}


def digest_message(payload: dict[str, Any]) -> tuple[str, str]:
    if payload.get("kind") == "first_sync":
        return (
            "Series tracker is set up",
            f"First sync: {payload.get('series', 0)} series checked, {payload.get('new_missing', 0)} missing, "
            f"{payload.get('new_upcoming', 0)} upcoming or TBA. Alerts start with the next change.",
        )
    lines: list[str] = []
    for event_type, items in (payload.get("groups") or {}).items():
        lines.append(f"{_DIGEST_HEADINGS.get(event_type, event_type)} ({len(items)})")
        for item in items[:15]:
            lines.append(f"- {item}")
        if len(items) > 15:
            lines.append(f"- and {len(items) - 15} more")
    return "Series tracker digest", "\n".join(lines) or "Nothing new."


# -- webhook ------------------------------------------------------------------------------------


def webhook_kind(url: str) -> str:
    host = (urlsplit(url).hostname or "").lower()
    if host in ("discord.com", "discordapp.com") or host.endswith(".discord.com"):
        return "discord"
    if host == "api.pushover.net":
        return "pushover"
    return "ntfy"


def make_sender(url: str, transport: httpx.AsyncBaseTransport | None = None) -> Sender:
    """Build a sender for ntfy (plain POST), Discord webhooks or Pushover."""
    kind = webhook_kind(url)

    async def send(event_type: str, title: str, body: str) -> None:
        kwargs: dict[str, Any] = {"timeout": 15.0, "follow_redirects": False}
        if transport is not None:
            kwargs["transport"] = transport
        async with httpx.AsyncClient(**kwargs) as client:
            if kind == "discord":
                resp = await client.post(url, json={"content": f"**{title}**\n{body}"[:1990]})
            elif kind == "pushover":
                parts = urlsplit(url)
                query = {k: v[0] for k, v in parse_qs(parts.query).items()}
                endpoint = f"{parts.scheme}://{parts.netloc}{parts.path}"
                resp = await client.post(endpoint, data={**query, "title": title, "message": body[:1000]})
            else:
                headers = {"Title": title.encode("ascii", "ignore").decode() or "Series tracker",
                           "Tags": "books"}
                resp = await client.post(url, content=body.encode("utf-8"), headers=headers)
            if resp.status_code >= 300:
                raise httpx.HTTPStatusError(f"webhook answered {resp.status_code}", request=resp.request,
                                            response=resp)

    return send


def _error_text(exc: Exception) -> str:
    """A short, secret-free description (never the URL)."""
    if isinstance(exc, httpx.HTTPStatusError):
        return f"HTTP {exc.response.status_code}"
    return type(exc).__name__


# -- delivery -----------------------------------------------------------------------------------


async def _due_rows(conn: aiosqlite.Connection, types: set[str], now: datetime) -> list[aiosqlite.Row]:
    marks = ",".join("?" for _ in types)
    cursor = await conn.execute(
        f"""
        SELECT * FROM notifications_log
        WHERE delivery_status = 'queued' AND event_type IN ({marks}) AND digest_id IS NULL
          AND (next_attempt_at IS NULL OR next_attempt_at <= ?)
        ORDER BY created_at LIMIT {BATCH}
        """,
        (*sorted(types), _utc(now)),
    )
    rows = list(await cursor.fetchall())
    await cursor.close()
    return rows


async def _deliver(
    conn: aiosqlite.Connection, rows: list[aiosqlite.Row], sender: Sender, now: datetime, result: DispatchResult
) -> None:
    """Send rows (no lock held), then record the outcomes under the write lock."""
    outcomes: list[tuple[aiosqlite.Row, Exception | None]] = []
    for row in rows:
        title, body = format_event(row["event_type"], json.loads(row["payload"] or "{}"))
        try:
            await sender(row["event_type"], title, body)
            outcomes.append((row, None))
        except Exception as exc:  # any webhook failure is retried, never raised
            outcomes.append((row, exc))
    async with get_write_lock():
        for row, exc in outcomes:
            if exc is None:
                await conn.execute(
                    "UPDATE notifications_log SET delivery_status = 'sent', sent_at = ?, attempts = attempts + 1, "
                    "last_error = NULL, next_attempt_at = NULL WHERE id = ?",
                    (_utc(now), row["id"]),
                )
                if row["event_type"] == "digest":
                    await conn.execute(
                        "UPDATE notifications_log SET delivery_status = 'sent', sent_at = ? "
                        "WHERE digest_id = ? AND delivery_status = 'queued'",
                        (_utc(now), row["id"]),
                    )
                result.sent += 1
                continue
            attempts = int(row["attempts"] or 0) + 1
            error = _error_text(exc)
            result.errors.append(f"{row['event_type']}: {error}")
            if attempts >= MAX_ATTEMPTS:
                await conn.execute(
                    "UPDATE notifications_log SET delivery_status = 'failed', attempts = ?, last_error = ?, "
                    "next_attempt_at = NULL WHERE id = ?",
                    (attempts, error, row["id"]),
                )
                result.failed += 1
            else:
                retry_at = now + timedelta(minutes=2**attempts)
                await conn.execute(
                    "UPDATE notifications_log SET attempts = ?, last_error = ?, next_attempt_at = ? WHERE id = ?",
                    (attempts, error, _utc(retry_at), row["id"]),
                )
                result.retrying += 1
        await conn.commit()


async def flush(
    conn: aiosqlite.Connection, cfg: Settings, now: datetime | None = None, sender: Sender | None = None
) -> DispatchResult:
    """Send every due instant-class event unless it is quiet hours (the 15-minute job)."""
    now = now or datetime.now(timezone.utc)
    result = DispatchResult()
    if not cfg.WEBHOOK_URL:
        return result
    if in_quiet_hours(cfg.QUIET_HOURS, now.astimezone(ZoneInfo(cfg.TZ))):
        result.held_for_quiet_hours = True
        return result
    sender = sender or make_sender(cfg.WEBHOOK_URL)
    rows = await _due_rows(conn, instant_types(cfg.NOTIFY_MODE), now)
    if rows:
        await _deliver(conn, rows, sender, now, result)
    return result


async def run_digest(
    conn: aiosqlite.Connection, cfg: Settings, now: datetime | None = None, sender: Sender | None = None
) -> DispatchResult:
    """Group queued digest-class events into one digest row and send it now."""
    now = now or datetime.now(timezone.utc)
    result = DispatchResult()
    types = digest_types(cfg.NOTIFY_MODE)
    if not types or not cfg.WEBHOOK_URL:
        return result
    marks = ",".join("?" for _ in types)
    async with get_write_lock():
        cursor = await conn.execute(
            f"""
            SELECT id, event_type, payload FROM notifications_log
            WHERE delivery_status = 'queued' AND digest_id IS NULL AND event_type IN ({marks})
            ORDER BY created_at
            """,
            tuple(sorted(types)),
        )
        rows = list(await cursor.fetchall())
        await cursor.close()
        if not rows:
            return result
        groups: dict[str, list[str]] = defaultdict(list)
        for row in rows:
            _, body = format_event(row["event_type"], json.loads(row["payload"] or "{}"))
            groups[row["event_type"]].append(body)
        digest_id = str(uuid.uuid4())
        period = now.astimezone(ZoneInfo(cfg.TZ)).strftime("%Y-%m-%dT%H:%M")
        await conn.execute(
            """
            INSERT INTO notifications_log (id, event_type, dedupe_key, delivery_status, payload, next_attempt_at)
            VALUES (?, 'digest', ?, 'queued', ?, ?)
            """,
            (digest_id, f"digest:{digest_id}",
             json.dumps({"kind": "scheduled", "period": period, "groups": groups, "count": len(rows)}),
             _utc(now + DIGEST_SEND_HOLD)),
        )
        await conn.executemany(
            "UPDATE notifications_log SET digest_id = ? WHERE id = ?", [(digest_id, r["id"]) for r in rows]
        )
        await conn.commit()
    cursor = await conn.execute("SELECT * FROM notifications_log WHERE id = ?", (digest_id,))
    digest_row = await cursor.fetchone()
    await cursor.close()
    await _deliver(conn, [digest_row], sender or make_sender(cfg.WEBHOOK_URL), now, result)
    return result


async def retry(conn: aiosqlite.Connection, notification_id: str) -> bool:
    """Requeue a failed (or stuck) row for the next flush. Returns False if not found."""
    async with get_write_lock():
        cursor = await conn.execute(
            "UPDATE notifications_log SET delivery_status = 'queued', attempts = 0, next_attempt_at = NULL "
            "WHERE id = ? AND delivery_status IN ('failed', 'queued')",
            (notification_id,),
        )
        changed = cursor.rowcount == 1
        await cursor.close()
        await conn.commit()
    return changed
