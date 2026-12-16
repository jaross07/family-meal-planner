"""SQLite connection management, pragma configuration, and migration runner."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path

import aiosqlite

from backend.config import PROJECT_DIR, get_settings

DEFAULT_MIGRATIONS_DIR = PROJECT_DIR / "migrations"

_write_lock: asyncio.Lock | None = None


def get_write_lock() -> asyncio.Lock:
    """Return the process-wide asyncio write lock for single-worker SQLite serialization."""
    global _write_lock
    if _write_lock is None:
        _write_lock = asyncio.Lock()
    return _write_lock


async def configure_connection(conn: aiosqlite.Connection) -> None:
    """Apply required SQLite pragmas and row factory on an open connection."""
    conn.row_factory = aiosqlite.Row
    await conn.execute("PRAGMA journal_mode=WAL;")
    await conn.execute("PRAGMA foreign_keys=ON;")
    await conn.execute("PRAGMA synchronous=NORMAL;")
    await conn.execute("PRAGMA busy_timeout=10000;")


@asynccontextmanager
async def open_db(db_path: str | Path | None = None) -> AsyncIterator[aiosqlite.Connection]:
    """Open an aiosqlite connection with v3 pragmas configured."""
    target = Path(db_path) if db_path is not None else get_settings().db_path
    target.parent.mkdir(parents=True, exist_ok=True)
    conn = await aiosqlite.connect(target)
    try:
        await configure_connection(conn)
        yield conn
    finally:
        await conn.close()


async def run_migrations(
    conn: aiosqlite.Connection,
    migrations_dir: Path | None = None,
) -> list[str]:
    """Apply unapplied *.sql migrations in filename order and return applied version names."""
    mig_dir = migrations_dir or DEFAULT_MIGRATIONS_DIR
    if not mig_dir.is_dir():
        raise FileNotFoundError(f"Migrations directory not found: {mig_dir}")

    cursor = await conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'schema_migrations'"
    )
    has_migrations_table = await cursor.fetchone() is not None
    await cursor.close()

    applied_versions: set[str] = set()
    if has_migrations_table:
        cursor = await conn.execute("SELECT version FROM schema_migrations")
        rows = await cursor.fetchall()
        await cursor.close()
        applied_versions = {row["version"] for row in rows}

    newly_applied: list[str] = []
    for sql_file in sorted(mig_dir.glob("*.sql")):
        version = sql_file.stem
        if version in applied_versions:
            continue

        sql_text = sql_file.read_text(encoding="utf-8")
        # Ensure any open transaction is closed before executescript, then run atomically.
        if conn.in_transaction:
            await conn.commit()
        await conn.executescript(f"BEGIN;\n{sql_text}\nCOMMIT;")
        await conn.execute(
            "INSERT OR IGNORE INTO schema_migrations (version) VALUES (?)",
            (version,),
        )
        await conn.commit()
        newly_applied.append(version)

    return newly_applied


async def init_db(
    db_path: str | Path | None = None,
    migrations_dir: Path | None = None,
) -> list[str]:
    """Initialize database directory, configure pragmas, and apply pending migrations."""
    async with open_db(db_path) as conn:
        return await run_migrations(conn, migrations_dir=migrations_dir)
