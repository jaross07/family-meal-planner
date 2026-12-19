"""Override audit (PLAN_V3 "Override Audit"): one row per changed field, in the caller's
transaction. Setting changes record only the key name; their values are always NULL."""

from __future__ import annotations

from typing import Any

import aiosqlite

from backend.auth import Actor


def _text(value: Any) -> str | None:
    if value is None:
        return None
    if isinstance(value, bool):
        return "1" if value else "0"
    return str(value)


async def audit(
    conn: aiosqlite.Connection,
    actor: Actor | str,
    entity_type: str,
    entity_id: str,
    field: str,
    old: Any = None,
    new: Any = None,
) -> None:
    name = actor.name if isinstance(actor, Actor) else actor
    if entity_type == "setting":
        old = new = None  # never log secrets, not even the non-secret ones
    await conn.execute(
        """
        INSERT INTO override_audit (entity_type, entity_id, field, old_value, new_value, actor)
        VALUES (?, ?, ?, ?, ?, ?)
        """,
        (entity_type, entity_id, field, _text(old), _text(new), name),
    )


async def audit_changes(
    conn: aiosqlite.Connection,
    actor: Actor | str,
    entity_type: str,
    entity_id: str,
    before: dict[str, Any],
    after: dict[str, Any],
) -> int:
    """Audit every field in ``after`` whose value differs from ``before``. Returns rows written."""
    written = 0
    for field, new in after.items():
        old = before.get(field)
        if _text(old) != _text(new):
            await audit(conn, actor, entity_type, entity_id, field, old, new)
            written += 1
    return written
