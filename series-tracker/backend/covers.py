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


async def fetch_cover(url: str, client: httpx.AsyncClient) -> bytes | None:
    """Download one cover from an allowlisted host. Returns the bytes, or None when skipped."""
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
        logger.info("cover download failed for %s: %r", urlsplit(url).hostname, exc)
        return None
    return b"".join(chunks)


async def download_covers(
    conn: aiosqlite.Connection,
    pending: dict[str, str],
    covers_dir: Path,
    transport: httpx.AsyncBaseTransport | None = None,
) -> dict[str, str]:
    """Write covers for ``{book_id: url}`` to disk. Reads only, so it needs no write lock.

    Returns ``{book_id: path}`` for :func:`record_cover_paths`.
    """
    if not pending:
        return {}
    kwargs: dict[str, object] = {"timeout": COVER_TIMEOUT_SECONDS}
    if transport is not None:
        kwargs["transport"] = transport
    written: dict[str, str] = {}
    covers_dir.mkdir(parents=True, exist_ok=True)
    async with httpx.AsyncClient(**kwargs) as client:  # type: ignore[arg-type]
        for book_id, url in pending.items():
            cursor = await conn.execute("SELECT cover_path FROM books WHERE id = ?", (book_id,))
            row = await cursor.fetchone()
            await cursor.close()
            if row is None or (row["cover_path"] and Path(row["cover_path"]).exists()):
                continue
            data = await fetch_cover(url, client)
            if data is None:
                continue
            target = covers_dir / f"{book_id}.jpg"
            tmp = target.with_suffix(".part")
            tmp.write_bytes(data)
            tmp.replace(target)
            written[book_id] = str(target)
    return written


async def record_cover_paths(conn: aiosqlite.Connection, paths: dict[str, str]) -> int:
    """Store downloaded cover paths (call under the write lock)."""
    await conn.executemany("UPDATE books SET cover_path = ? WHERE id = ?", [(p, b) for b, p in paths.items()])
    return len(paths)
