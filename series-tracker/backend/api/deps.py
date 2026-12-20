"""Shared request dependencies and small SQL helpers for the routers."""

from __future__ import annotations

from collections.abc import AsyncIterator
from typing import Any

import aiosqlite
from fastapi import HTTPException, Request, status

from backend.config import Settings
from backend.db import open_db
from backend.settings_store import effective_settings

MAX_PAGE = 200


async def get_conn(request: Request) -> AsyncIterator[aiosqlite.Connection]:
    async with open_db(request.app.state.settings.db_path) as conn:
        yield conn


def base_settings(request: Request) -> Settings:
    return request.app.state.settings


async def current_settings(request: Request, conn: aiosqlite.Connection) -> Settings:
    """.env values overlaid with keys rotated in the UI."""
    return await effective_settings(conn, request.app.state.settings)


async def fetch_all(conn: aiosqlite.Connection, sql: str, params: tuple[Any, ...] = ()) -> list[dict[str, Any]]:
    cursor = await conn.execute(sql, params)
    rows = [dict(r) for r in await cursor.fetchall()]
    await cursor.close()
    return rows


async def fetch_one(conn: aiosqlite.Connection, sql: str, params: tuple[Any, ...] = ()) -> dict[str, Any] | None:
    cursor = await conn.execute(sql, params)
    row = await cursor.fetchone()
    await cursor.close()
    return dict(row) if row is not None else None


async def require_row(conn: aiosqlite.Connection, table: str, row_id: str) -> dict[str, Any]:
    """Fetch one row by id from a fixed table name, or 404."""
    assert table in {"books", "series", "authors", "narrators", "abs_profiles", "notifications_log"}
    row = await fetch_one(conn, f"SELECT * FROM {table} WHERE id = ?", (row_id,))
    if row is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, f"{table[:-1] if table.endswith('s') else table} not found")
    return row


def page(limit: int, offset: int) -> tuple[int, int]:
    return max(1, min(limit, MAX_PAGE)), max(0, offset)
