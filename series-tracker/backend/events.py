"""Notification queueing (``notifications_log``) with the PLAN_V3 dedupe-key rules.

Delivery (instant/digest routing, quiet hours, retries) is Session 4's dispatcher. This module only
writes rows: ``queued`` normally, ``suppressed`` during first-sync suppression.
"""

from __future__ import annotations

import json
import uuid
from typing import Any

import aiosqlite


def dedupe_key(event_type: str, **parts: Any) -> str:
    """Build the dedupe key for an event, following the table in PLAN_V3 Section 4."""
    if event_type == "new_announcement":
        return f"new:{parts['book_id']}"
    if event_type == "date_assigned":
        return f"assigned:{parts['book_id']}:{parts['new_date']}"
    if event_type == "date_changed":
        return f"changed:{parts['book_id']}:{parts['new_date']}"
    if event_type == "released_today":
        return f"released:{parts['book_id']}:{parts['release_date']}"
    if event_type == "narrator_change":
        return f"narrchg:{parts['book_id']}:{parts['narrator_id']}"
    if event_type == "narrator_new_release":
        return f"narrnew:{parts['narrator_id']}:{parts['asin']}"
    if event_type == "new_series_launch":
        return f"series:{parts['series_id']}"
    if event_type == "provider_degraded":
        return f"degraded:{parts['provider']}:{parts['last_healthy_at']}"
    if event_type == "backup_failed":
        return f"backup:{parts['snapshot_file']}"
    if event_type == "digest":
        return f"digest:{parts['period_start']}"
    raise ValueError(f"no dedupe rule for event type {event_type!r}")


async def queue_event(
    conn: aiosqlite.Connection,
    event_type: str,
    payload: dict[str, Any],
    *,
    suppressed: bool = False,
    book_id: str | None = None,
    series_id: str | None = None,
    narrator_id: str | None = None,
    provider_name: str | None = None,
    **key_parts: Any,
) -> bool:
    """Insert one notification row. Returns True when a new row was written (not a duplicate)."""
    parts = {"book_id": book_id, "series_id": series_id, "narrator_id": narrator_id, **key_parts}
    key = dedupe_key(event_type, **parts)
    cursor = await conn.execute(
        """
        INSERT INTO notifications_log
            (id, book_id, series_id, narrator_id, provider_name, event_type, dedupe_key, delivery_status, payload)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
        ON CONFLICT(dedupe_key) DO NOTHING
        """,
        (
            str(uuid.uuid4()),
            book_id,
            series_id,
            narrator_id,
            provider_name,
            event_type,
            key,
            "suppressed" if suppressed else "queued",
            json.dumps(payload, default=str),
        ),
    )
    written = cursor.rowcount == 1
    await cursor.close()
    return written
