"""Cover cache: ``/data/covers/{book_id}.jpg``, fetched only from allowlisted image hosts."""

from __future__ import annotations

import logging
from pathlib import Path
from urllib.parse import urlsplit

import aiosqlite
import httpx

logger = logging.getLogger(__name__)

# Suffix match on the hostname: Audible/Amazon, Apple, Google Books, Open Library, Hardcover.
COVER_HOST_SUFFIXES: tuple[str, ...] = (
    "media-amazon.com",
    "ssl-images-amazon.com",
    "mzstatic.com",
    "books.google.com",
    "googleusercontent.com",
    "covers.openlibrary.org",
    "hardcover.app",
)
MAX_COVER_BYTES = 5 * 1024 * 1024
COVER_TIMEOUT_SECONDS = 15.0


def cover_host_allowed(url: str) -> bool:
    parts = urlsplit(url)
    host = (parts.hostname or "").lower()
    if parts.scheme != "https" or not host:
        return False
    return any(host == s or host.endswith("." + s) for s in COVER_HOST_SUFFIXES)


async def cache_cover(
    conn: aiosqlite.Connection,
    book_id: str,
    url: str,
    covers_dir: Path,
    client: httpx.AsyncClient,
) -> str | None:
    """Download one cover and set ``books.cover_path``. Returns the path, or None when skipped."""
    if not cover_host_allowed(url):
        logger.info("cover host not allowed: %s", urlsplit(url).hostname)
        return None
    try:
        async with client.stream("GET", url, follow_redirects=False) as resp:
            if resp.status_code != 200:
                return None
            if not (resp.headers.get("content-type") or "").startswith("image/"):
                return None
            chunks: list[bytes] = []
            size = 0
            async for chunk in resp.aiter_bytes():
                size += len(chunk)
                if size > MAX_COVER_BYTES:
                    return None
                chunks.append(chunk)
    except httpx.HTTPError as exc:
        logger.info("cover download failed for %s: %r", book_id, exc)
        return None

    covers_dir.mkdir(parents=True, exist_ok=True)
    target = covers_dir / f"{book_id}.jpg"
    tmp = target.with_suffix(".part")
    tmp.write_bytes(b"".join(chunks))
    tmp.replace(target)
    await conn.execute("UPDATE books SET cover_path = ? WHERE id = ?", (str(target), book_id))
    return str(target)


async def cache_missing_covers(
    conn: aiosqlite.Connection,
    pending: dict[str, str],
    covers_dir: Path,
    transport: httpx.AsyncBaseTransport | None = None,
) -> int:
    """Fetch covers for ``{book_id: url}`` where the book has no cached cover yet."""
    if not pending:
        return 0
    kwargs = {"timeout": COVER_TIMEOUT_SECONDS}
    if transport is not None:
        kwargs["transport"] = transport  # type: ignore[assignment]
    cached = 0
    async with httpx.AsyncClient(**kwargs) as client:  # type: ignore[arg-type]
        for book_id, url in pending.items():
            cursor = await conn.execute("SELECT cover_path FROM books WHERE id = ?", (book_id,))
            row = await cursor.fetchone()
            await cursor.close()
            if row is None or (row["cover_path"] and Path(row["cover_path"]).exists()):
                continue
            if await cache_cover(conn, book_id, url, covers_dir, client):
                cached += 1
    return cached
