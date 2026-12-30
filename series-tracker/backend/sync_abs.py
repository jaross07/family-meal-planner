"""Step A: Audiobookshelf (ABS) HTTP library & per-profile progress sync."""

from __future__ import annotations

import json
import logging
import re
import sqlite3
import time
import uuid
from collections import Counter, defaultdict
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import aiosqlite
import httpx

from backend.config import Settings, get_settings
from backend.crypto import SettingsCryptoError, decrypt_secret
from backend.db import get_write_lock, init_db, open_db
from backend.edition_coverage import refresh_edition_coverage
from backend.matcher import (
    _alt_asins,
    apply_omnibus_ownership,
    fold_same_position,
    forget_wrong_match,
    position_holder,
    rebuild_search_index,
    replace_wrong_asin,
    switch_edition_asin,
    take_asin,
)
from backend.normalize import author_key, normalize_text, parse_sequence
from backend.removals import apply_vanished_items, fetch_user_progress, store_user_progress

logger = logging.getLogger(__name__)

ABS_PAGE_LIMIT = 500
ABS_TIMEOUT_SECONDS = 30.0


@dataclass
class ProfileSyncStatus:
    """Outcome for a single family profile during progress sync."""

    profile_id: str
    display_name: str
    status: str  # "healthy" | "degraded"
    items_synced: int = 0
    error: str | None = None


@dataclass
class ABSSyncResult:
    """Summary returned by sync_abs_library."""

    run_id: str
    status: str
    duration_seconds: float
    items_processed: int = 0
    series_processed: int = 0
    authors_upserted: int = 0
    series_upserted: int = 0
    books_upserted: int = 0
    books_transitioned_owned: int = 0
    pending_ingest_expired: int = 0
    profile_statuses: list[ProfileSyncStatus] = field(default_factory=list)
    hygiene_counts: dict[str, int] = field(default_factory=dict)
    rescan_triggered: bool = False
    error_summary: str | None = None


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S")


def _extract_item_fields(item: dict[str, Any]) -> dict[str, Any]:
    """Extract normalized item fields from an ABS library item payload."""
    media = item.get("media") or {}
    meta = media.get("metadata") or {}

    title = (meta.get("title") or item.get("title") or "Untitled").strip()

    # Author extraction: prefer structured authors list when present, else authorName.
    abs_author_id: str | None = None
    author_name = ""
    authors_list = meta.get("authors")
    if isinstance(authors_list, list) and authors_list:
        first_author = authors_list[0] or {}
        if isinstance(first_author, dict):
            abs_author_id = first_author.get("id") or None
            author_name = (first_author.get("name") or "").strip()
    if not author_name:
        raw_author_name = (meta.get("authorName") or "").strip()
        if raw_author_name:
            # Handle multi-author strings like "Author A, Author B" for primary author.
            author_name = raw_author_name.split(",")[0].strip() or raw_author_name
    if not author_name:
        author_name = "Unknown Author"

    # Series & sequence extraction: check structured series first, then seriesName.
    series_name: str | None = None
    sequence: str | None = None
    abs_series_id: str | None = None

    raw_series = meta.get("series")
    if isinstance(raw_series, list) and raw_series:
        primary = raw_series[0] or {}
        if isinstance(primary, dict):
            abs_series_id = primary.get("id") or None
            series_name = (primary.get("name") or "").strip() or None
            seq_val = primary.get("sequence")
            sequence = str(seq_val).strip() if seq_val is not None and str(seq_val).strip() else None
    elif isinstance(raw_series, dict) and raw_series:
        abs_series_id = raw_series.get("id") or None
        series_name = (raw_series.get("name") or "").strip() or None
        seq_val = raw_series.get("sequence")
        sequence = str(seq_val).strip() if seq_val is not None and str(seq_val).strip() else None

    if series_name is None:
        raw_series_name = (meta.get("seriesName") or "").strip()
        if raw_series_name:
            # ABS formats multi-series as "Series A #1, Series B #2".
            first_entry = raw_series_name.split(",")[0].strip()
            if " #" in first_entry:
                name_part, seq_part = first_entry.rsplit(" #", 1)
                series_name = name_part.strip() or None
                sequence = seq_part.strip() or None
            else:
                series_name = first_entry or None

    asin = (meta.get("asin") or "").strip() or None
    isbn = (meta.get("isbn") or "").strip() or None
    publisher = (meta.get("publisher") or "").strip() or None
    description = (meta.get("description") or "").strip() or None
    rel_path = (item.get("relPath") or "").strip() or None
    added_at = item.get("addedAt")
    size = item.get("size") if isinstance(item.get("size"), (int, float)) else media.get("size")
    size_bytes = int(size) if isinstance(size, (int, float)) and size >= 0 else None

    return {
        "abs_item_id": str(item["id"]),
        "title": title,
        "author_name": author_name,
        "abs_author_id": abs_author_id,
        "series_name": series_name,
        "sequence": sequence,
        "abs_series_id": abs_series_id,
        "asin": asin,
        "isbn": isbn,
        "publisher": publisher,
        "description": description,
        "rel_path": rel_path,
        "size_bytes": size_bytes,
        "added_at": int(added_at) if added_at is not None else None,
    }


def _number_in_series(series_name: str, title: str) -> str | None:
    """The number the series ``title`` has in ABS's "Series A #1, Series B #2" (a name can hold commas).
    None when the name fits in two places that differ ("Star Wars, Legends #3, Legends #1")."""
    numbers = {n.strip() for n in re.findall(rf"(?:^|, ){re.escape(title)}(?: #([^,]+))?(?=, |$)", series_name)}
    return numbers.pop() or None if len(numbers) == 1 else None


def _parse_aliases(aliases_json: str | None) -> set[str]:
    if not aliases_json:
        return set()
    try:
        loaded = json.loads(aliases_json)
        if isinstance(loaded, list):
            return {normalize_text(str(item)) for item in loaded if str(item).strip()}
    except (ValueError, TypeError):
        pass
    return set()


async def _fetch_paginated(
    client: httpx.AsyncClient,
    url: str,
    headers: dict[str, str],
    extra_params: dict[str, Any] | None = None,
) -> list[dict[str, Any]]:
    """Paginate an ABS list endpoint with limit=500 until all items are retrieved."""
    all_results: list[dict[str, Any]] = []
    page = 0
    while True:
        params: dict[str, Any] = {"limit": ABS_PAGE_LIMIT, "page": page}
        if extra_params:
            params.update(extra_params)
        resp = await client.get(url, headers=headers, params=params)
        resp.raise_for_status()
        payload = resp.json()
        results = payload.get("results") or []
        all_results.extend(results)
        total = payload.get("total")
        if not results:
            break
        if total is not None and len(all_results) >= int(total):
            break
        if total is None and len(results) < ABS_PAGE_LIMIT:
            break
        page += 1
    return all_results


async def _resolve_profile_token(
    conn: aiosqlite.Connection,
    profile: aiosqlite.Row,
    settings: Settings,
) -> str:
    """Resolve decrypted token for a profile from app_settings, with .env fallback for default."""
    token_key = profile["token_setting_key"]
    cursor = await conn.execute(
        "SELECT encrypted_value FROM app_settings WHERE key = ?",
        (token_key,),
    )
    row = await cursor.fetchone()
    await cursor.close()

    if row is not None:
        return decrypt_secret(row["encrypted_value"], settings.SETTINGS_ENCRYPTION_KEY)

    if token_key == "ABS_API_TOKEN" and settings.ABS_API_TOKEN:
        return settings.ABS_API_TOKEN

    raise SettingsCryptoError(f"No token configured for profile key '{token_key}'")


async def _ensure_default_profile(conn: aiosqlite.Connection, settings: Settings) -> None:
    """Seed the default abs_profiles row from ABS_API_TOKEN on first run."""
    cursor = await conn.execute("SELECT id FROM abs_profiles WHERE is_default = 1 LIMIT 1")
    existing = await cursor.fetchone()
    await cursor.close()
    if existing is not None:
        return

    cursor = await conn.execute(
        "SELECT 1 FROM app_settings WHERE key = 'ABS_API_TOKEN' LIMIT 1"
    )
    has_db_token = await cursor.fetchone() is not None
    await cursor.close()

    if not settings.ABS_API_TOKEN and not has_db_token:
        return

    await conn.execute(
        """
        INSERT INTO abs_profiles (id, display_name, abs_user_id, token_setting_key, is_default, active)
        VALUES (?, 'Default', NULL, 'ABS_API_TOKEN', 1, 1)
        """,
        (str(uuid.uuid4()),),
    )


@dataclass
class _ProfileRead:
    """What ABS answered for one profile, not stored yet."""

    profile: aiosqlite.Row
    status: ProfileSyncStatus
    abs_user_id: str | None = None
    abs_username: str | None = None
    progress_by_item: dict[str, tuple[float, int, int | None]] = field(default_factory=dict)


async def _read_profile(
    client: httpx.AsyncClient,
    conn: aiosqlite.Connection,
    profile: aiosqlite.Row,
    settings: Settings,
    owned_item_ids: set[str],
) -> _ProfileRead:
    """Read one ABS profile's listening progress; failures stay isolated. Writes nothing."""
    profile_id = profile["id"]
    display_name = profile["display_name"]

    try:
        token = await _resolve_profile_token(conn, profile, settings)
    except Exception as exc:
        return _ProfileRead(profile, ProfileSyncStatus(
            profile_id=profile_id,
            display_name=display_name,
            status="degraded",
            error=f"Token resolution failed: {exc}",
        ))

    headers = {"Authorization": f"Bearer {token}"}
    progress_by_item: dict[str, tuple[float, int, int | None]] = {}
    abs_user_id: str | None = None
    abs_username: str | None = None

    try:
        me_resp = await client.get(f"{settings.ABS_URL}/api/me", headers=headers)
        me_resp.raise_for_status()
        me_data = me_resp.json()
        abs_user_id = me_data.get("id") or None
        abs_username = me_data.get("username") or None

        for entry in me_data.get("mediaProgress") or []:
            item_id = entry.get("libraryItemId")
            if not item_id or str(item_id) not in owned_item_ids:
                continue
            prog = float(entry.get("progress") or 0.0)
            finished = 1 if entry.get("isFinished") else 0
            last_ts = entry.get("lastUpdate")
            progress_by_item[str(item_id)] = (
                prog,
                finished,
                int(last_ts) if last_ts is not None else None,
            )

        in_prog_resp = await client.get(
            f"{settings.ABS_URL}/api/me/items-in-progress",
            headers=headers,
        )
        in_prog_resp.raise_for_status()
        in_prog_data = in_prog_resp.json()
        for item in in_prog_data.get("libraryItems") or []:
            item_id = item.get("id")
            if not item_id or str(item_id) not in owned_item_ids:
                continue
            item_id_str = str(item_id)
            media_prog = item.get("mediaProgress") or {}
            prog = float(media_prog.get("progress") or item.get("progress") or 0.0)
            finished = 1 if media_prog.get("isFinished") else 0
            last_ts = media_prog.get("lastUpdate") or item.get("progressLastUpdate")
            existing = progress_by_item.get(item_id_str)
            if existing is None or (last_ts and (existing[2] or 0) <= int(last_ts)):
                progress_by_item[item_id_str] = (
                    prog,
                    finished,
                    int(last_ts) if last_ts is not None else (existing[2] if existing else None),
                )
    except Exception as exc:
        return _ProfileRead(profile, ProfileSyncStatus(
            profile_id=profile_id,
            display_name=display_name,
            status="degraded",
            error=f"ABS profile API error: {exc}",
        ))

    return _ProfileRead(
        profile,
        ProfileSyncStatus(profile_id=profile_id, display_name=display_name, status="healthy",
                          items_synced=len(progress_by_item)),
        abs_user_id, abs_username, progress_by_item,
    )


async def _store_profile(conn: aiosqlite.Connection, read: _ProfileRead) -> ProfileSyncStatus:
    """Store what :func:`_read_profile` found. The caller holds the write lock and commits."""
    if read.status.status != "healthy":
        return read.status
    abs_user_id, abs_username = read.abs_user_id, read.abs_username
    profile_id = read.profile["id"]
    cursor = await conn.execute("SELECT * FROM abs_profiles WHERE id = ?", (profile_id,))
    profile = await cursor.fetchone()
    await cursor.close()
    if profile is None:
        return read.status  # deleted in Settings while ABS was being read
    display_name = profile["display_name"]

    if abs_user_id and not profile["abs_user_id"]:
        # Avoid UNIQUE conflict if another profile row already claims this abs_user_id.
        cursor = await conn.execute(
            "SELECT id FROM abs_profiles WHERE abs_user_id = ? AND id <> ?",
            (abs_user_id, profile_id),
        )
        conflict = await cursor.fetchone()
        await cursor.close()
        if conflict is None:
            new_name = (
                abs_username
                if (profile["is_default"] and display_name == "Default" and abs_username)
                else display_name
            )
            await conn.execute(
                "UPDATE abs_profiles SET abs_user_id = ?, display_name = ? WHERE id = ?",
                (abs_user_id, new_name, profile_id),
            )
            read.status.display_name = new_name

    if read.progress_by_item:
        rows = [
            (profile_id, item_id, prog, finished, last_ts)
            for item_id, (prog, finished, last_ts) in read.progress_by_item.items()
        ]
        await conn.executemany(
            """
            INSERT INTO profile_progress (profile_id, abs_item_id, progress, is_finished, last_listened_at)
            VALUES (?, ?, ?, ?, ?)
            ON CONFLICT(profile_id, abs_item_id) DO UPDATE SET
                progress = excluded.progress,
                is_finished = excluded.is_finished,
                last_listened_at = excluded.last_listened_at
            """,
            rows,
        )

    return read.status


async def _record_provider_health(
    conn: aiosqlite.Connection,
    provider_name: str,
    status: str,
    http_status: int | None,
    error_message: str | None = None,
) -> None:
    now_iso = _utc_now_iso()
    last_healthy = now_iso if status == "healthy" else None
    await conn.execute(
        """
        INSERT INTO provider_health (provider_name, status, http_status, schema_valid, error_message, last_checked_at, last_healthy_at)
        VALUES (?, ?, ?, 1, ?, ?, ?)
        ON CONFLICT(provider_name) DO UPDATE SET
            status = excluded.status,
            http_status = excluded.http_status,
            schema_valid = excluded.schema_valid,
            error_message = excluded.error_message,
            last_checked_at = excluded.last_checked_at,
            last_healthy_at = COALESCE(excluded.last_healthy_at, provider_health.last_healthy_at)
        """,
        (provider_name, status, http_status, error_message, now_iso, last_healthy),
    )


async def fetch_hygiene_counts(conn: aiosqlite.Connection) -> dict[str, int]:
    """Return grouped issue counts from the live v_abs_hygiene view."""
    counts = {
        "missing_asin": 0,
        "missing_series": 0,
        "unparseable_sequence": 0,
        "duplicate_asin": 0,
    }
    cursor = await conn.execute("SELECT issue, COUNT(*) AS cnt FROM v_abs_hygiene GROUP BY issue")
    rows = await cursor.fetchall()
    await cursor.close()
    for row in rows:
        counts[row["issue"]] = int(row["cnt"])
    return counts


async def sync_abs_library(
    db_path: str | Path | None = None,
    settings: Settings | None = None,
    trigger_scan: bool = False,
    transport: httpx.AsyncBaseTransport | None = None,
) -> ABSSyncResult:
    """Execute Step A: pull ABS library items & series, sync profiles, upsert entities, and compute hygiene."""
    cfg = settings or get_settings()
    if not cfg.has_abs_credentials:
        raise ValueError("ABS_URL, ABS_API_TOKEN, and ABS_LIBRARY_ID must be configured")

    started_wall = time.perf_counter()
    run_id = str(uuid.uuid4())
    started_iso = _utc_now_iso()

    await init_db(db_path or cfg.db_path)

    async with open_db(db_path or cfg.db_path) as conn:
        async with get_write_lock():
            await conn.execute(
                """
                INSERT INTO sync_runs (id, job_type, started_at, status)
                VALUES (?, 'abs_sync', ?, 'running')
                """,
                (run_id, started_iso),
            )
            await conn.commit()

        admin_headers = {"Authorization": f"Bearer {cfg.ABS_API_TOKEN}"}
        rescan_triggered = False

        try:
            client_kwargs: dict[str, Any] = {"timeout": ABS_TIMEOUT_SECONDS}
            if transport is not None:
                client_kwargs["transport"] = transport

            async with httpx.AsyncClient(**client_kwargs) as client:
                if trigger_scan:
                    scan_resp = await client.post(
                        f"{cfg.ABS_URL}/api/libraries/{cfg.ABS_LIBRARY_ID}/scan",
                        headers=admin_headers,
                    )
                    scan_resp.raise_for_status()
                    rescan_triggered = True

                raw_items = await _fetch_paginated(
                    client,
                    f"{cfg.ABS_URL}/api/libraries/{cfg.ABS_LIBRARY_ID}/items",
                    headers=admin_headers,
                    extra_params={"minified": 1},
                )
                raw_series = await _fetch_paginated(
                    client,
                    f"{cfg.ABS_URL}/api/libraries/{cfg.ABS_LIBRARY_ID}/series",
                    headers=admin_headers,
                )

                extracted_items = [_extract_item_fields(item) for item in raw_items]
                owned_item_ids = {item["abs_item_id"] for item in extracted_items}
                items_by_id = {item["abs_item_id"]: item for item in extracted_items}
                # ABS can list an item twice when the library changes between two pages.
                extracted_items = list(items_by_id.values())

                # An empty answer from a library that had books is ABS failing (a scan glitch, a
                # dropped mount), not everything having been deleted.
                if not extracted_items:
                    cursor = await conn.execute(
                        "SELECT max((SELECT COUNT(*) FROM owned_items), "
                        "(SELECT COUNT(DISTINCT abs_item_id) FROM books)) AS known")
                    known_items = (await cursor.fetchone())["known"]
                    await cursor.close()
                    if known_items:
                        raise RuntimeError(f"Audiobookshelf listed no items, but the library had {known_items}; "
                                           "nothing was changed")

                # Seed default profile if missing, then read all active profiles.
                async with get_write_lock():
                    await _ensure_default_profile(conn, cfg)
                    await conn.commit()
                cursor = await conn.execute(
                    "SELECT * FROM abs_profiles WHERE active = 1 ORDER BY is_default DESC, created_at ASC"
                )
                active_profiles = await cursor.fetchall()
                await cursor.close()
                profile_reads = [
                    await _read_profile(client, conn, prof, cfg, owned_item_ids) for prof in active_profiles
                ]

                # Every ABS user's listening, for the removal list (admin token; no per-user token).
                user_progress = await fetch_user_progress(client, cfg)
                if user_progress is not None:
                    async with get_write_lock():
                        await store_user_progress(conn, user_progress)
                        await conn.commit()

                authors_upserted = 0
                series_upserted = 0
                books_upserted = 0
                books_transitioned = 0

                # Steps 1 to 5 are one transaction: after a crash the next sync must still see what each
                # item looked like before (step 1), or it would miss a correction made in ABS.
                async with get_write_lock():
                    # The author, main series and ASIN each item had in ABS at the last sync, to tell a
                    # correction made in ABS from a placement the matcher made.
                    cursor = await conn.execute("SELECT abs_item_id, author_name, series_name, asin FROM owned_items")
                    prev_rows = await cursor.fetchall()
                    await cursor.close()
                    prev_author_by_item = {r["abs_item_id"]: r["author_name"] for r in prev_rows}
                    prev_series_by_item = {r["abs_item_id"]: r["series_name"] for r in prev_rows}
                    prev_asin_by_item = {r["abs_item_id"]: r["asin"] for r in prev_rows}

                    # 1. Bulk upsert owned_items and remove items deleted from ABS.
                    await conn.executemany(
                        """
                        INSERT INTO owned_items (abs_item_id, title, author_name, series_name, sequence, asin, isbn, rel_path, added_at,
                                                 size_bytes)
                        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                        ON CONFLICT(abs_item_id) DO UPDATE SET
                            title = excluded.title,
                            author_name = excluded.author_name,
                            series_name = excluded.series_name,
                            sequence = excluded.sequence,
                            asin = excluded.asin,
                            isbn = excluded.isbn,
                            rel_path = excluded.rel_path,
                            added_at = excluded.added_at,
                            size_bytes = excluded.size_bytes
                        """,
                        [
                            (
                                it["abs_item_id"],
                                it["title"],
                                it["author_name"],
                                it["series_name"],
                                it["sequence"],
                                it["asin"],
                                it["isbn"],
                                it["rel_path"],
                                it["added_at"],
                                it["size_bytes"],
                            )
                            for it in extracted_items
                        ],
                    )
                    if owned_item_ids:
                        await conn.execute("CREATE TEMP TABLE IF NOT EXISTS _live_abs_items (abs_item_id TEXT PRIMARY KEY)")
                        await conn.execute("DELETE FROM _live_abs_items")
                        await conn.executemany(
                            "INSERT INTO _live_abs_items (abs_item_id) VALUES (?)",
                            [(item_id,) for item_id in owned_item_ids],
                        )
                        await conn.execute(
                            "DELETE FROM owned_items WHERE abs_item_id NOT IN (SELECT abs_item_id FROM _live_abs_items)"
                        )
                    else:
                        await conn.execute("DELETE FROM owned_items")

                    # 2. Store the profiles' listening progress (it refers to owned_items).
                    profile_statuses = [await _store_profile(conn, read) for read in profile_reads]

                    # 3. Entity creation, watchlist re-linking & ownership realignment.
                    # Load existing authors & series for fast in-memory matching/re-linking.
                    cursor = await conn.execute(
                        "SELECT id, name, normalized_name, abs_author_id, aliases_json FROM authors"
                    )
                    author_rows = await cursor.fetchall()
                    await cursor.close()

                    author_by_abs: dict[str, str] = {}
                    author_by_norm: dict[str, tuple[str, str | None]] = {}
                    author_norm_by_id: dict[str, set[str]] = {}
                    author_aliases: list[tuple[str, str | None, set[str]]] = []
                    for row in author_rows:
                        if row["abs_author_id"]:
                            author_by_abs[row["abs_author_id"]] = row["id"]
                        author_by_norm[row["normalized_name"]] = (row["id"], row["abs_author_id"])
                        aliases = _parse_aliases(row["aliases_json"])
                        author_norm_by_id[row["id"]] = {row["normalized_name"], *aliases}
                        if aliases:
                            author_aliases.append((row["id"], row["abs_author_id"], aliases))

                    async def resolve_or_upsert_author(name: str, abs_author_id: str | None) -> str:
                        nonlocal authors_upserted
                        norm = normalize_text(name) or "unknown author"
                        if abs_author_id and abs_author_id in author_by_abs:
                            return author_by_abs[abs_author_id]

                        if norm in author_by_norm:
                            existing_id, existing_abs = author_by_norm[norm]
                            if abs_author_id and existing_abs is None:
                                await conn.execute(
                                    "UPDATE authors SET abs_author_id = ?, updated_at = CURRENT_TIMESTAMP WHERE id = ?",
                                    (abs_author_id, existing_id),
                                )
                                author_by_abs[abs_author_id] = existing_id
                                author_by_norm[norm] = (existing_id, abs_author_id)
                            return existing_id

                        for alias_id, alias_abs, aliases in author_aliases:
                            if norm in aliases and (abs_author_id is None or alias_abs is None):
                                if abs_author_id and alias_abs is None:
                                    await conn.execute(
                                        "UPDATE authors SET abs_author_id = ?, updated_at = CURRENT_TIMESTAMP WHERE id = ?",
                                        (abs_author_id, alias_id),
                                    )
                                    author_by_abs[abs_author_id] = alias_id
                                return alias_id

                        # "JRR Tolkien" here, "J. R. R. Tolkien" followed under Audible's spelling.
                        # Two authors that Audiobookshelf keeps apart stay apart.
                        for other_norm, (other_id, other_abs) in list(author_by_norm.items()):
                            if author_key(other_norm) == author_key(norm) and (abs_author_id is None or other_abs is None):
                                if abs_author_id:
                                    await conn.execute(
                                        "UPDATE authors SET abs_author_id = ?, updated_at = CURRENT_TIMESTAMP WHERE id = ?",
                                        (abs_author_id, other_id),
                                    )
                                    author_by_abs[abs_author_id] = other_id
                                    author_by_norm[other_norm] = (other_id, abs_author_id)
                                author_by_norm[norm] = author_by_norm[other_norm]
                                author_norm_by_id.setdefault(other_id, set()).add(norm)
                                return other_id

                        new_id = str(uuid.uuid4())
                        await conn.execute(
                            """
                            INSERT INTO authors (id, name, normalized_name, abs_author_id)
                            VALUES (?, ?, ?, ?)
                            """,
                            (new_id, name, norm, abs_author_id),
                        )
                        if abs_author_id:
                            author_by_abs[abs_author_id] = new_id
                        author_by_norm[norm] = (new_id, abs_author_id)
                        author_norm_by_id[new_id] = {norm}
                        authors_upserted += 1
                        return new_id

                    # Load existing series.
                    cursor = await conn.execute(
                        "SELECT id, author_id, normalized_title, abs_series_id, mapping_locked, aliases_json FROM series"
                    )
                    series_rows = await cursor.fetchall()
                    await cursor.close()

                    series_by_abs: dict[str, tuple[str, str]] = {}
                    series_by_key: dict[tuple[str, str], tuple[str, str | None, int]] = {}
                    series_info: dict[str, dict[str, Any]] = {}  # id -> author_id, norm, locked
                    series_aliases: list[tuple[str, str, str | None, int, set[str]]] = []
                    for row in series_rows:
                        if row["abs_series_id"]:
                            series_by_abs[row["abs_series_id"]] = (row["id"], row["author_id"])
                        series_by_key[(row["author_id"], row["normalized_title"])] = (
                            row["id"],
                            row["abs_series_id"],
                            int(row["mapping_locked"]),
                        )
                        series_info[row["id"]] = {"author_id": row["author_id"], "norm": row["normalized_title"],
                                                  "locked": int(row["mapping_locked"])}
                        aliases = _parse_aliases(row["aliases_json"])
                        if aliases:
                            series_aliases.append(
                                (row["id"], row["author_id"], row["abs_series_id"], int(row["mapping_locked"]), aliases)
                            )

                    async def resolve_or_upsert_series(
                        title: str,
                        author_id: str,
                        abs_series_id: str | None,
                    ) -> str:
                        nonlocal series_upserted
                        norm_title = normalize_text(title) or "untitled series"
                        if abs_series_id and abs_series_id in series_by_abs:
                            return series_by_abs[abs_series_id][0]

                        key = (author_id, norm_title)
                        if key in series_by_key:
                            existing_id, existing_abs, locked = series_by_key[key]
                            if abs_series_id and existing_abs is None and not locked:
                                await conn.execute(
                                    "UPDATE series SET abs_series_id = ?, updated_at = CURRENT_TIMESTAMP WHERE id = ?",
                                    (abs_series_id, existing_id),
                                )
                                series_by_abs[abs_series_id] = (existing_id, author_id)
                                series_by_key[key] = (existing_id, abs_series_id, locked)
                            return existing_id

                        for s_id, s_author_id, s_abs, s_locked, aliases in series_aliases:
                            if s_author_id == author_id and norm_title in aliases and s_abs is None:
                                if abs_series_id and not s_locked:
                                    await conn.execute(
                                        "UPDATE series SET abs_series_id = ?, updated_at = CURRENT_TIMESTAMP WHERE id = ?",
                                        (abs_series_id, s_id),
                                    )
                                    series_by_abs[abs_series_id] = (s_id, author_id)
                                return s_id

                        new_id = str(uuid.uuid4())
                        await conn.execute(
                            """
                            INSERT INTO series (id, title, normalized_title, author_id, abs_series_id)
                            VALUES (?, ?, ?, ?, ?)
                            """,
                            (new_id, title, norm_title, author_id, abs_series_id),
                        )
                        if abs_series_id:
                            series_by_abs[abs_series_id] = (new_id, author_id)
                        series_by_key[key] = (new_id, abs_series_id, 0)
                        series_info[new_id] = {"author_id": author_id, "norm": norm_title, "locked": 0}
                        series_upserted += 1
                        return new_id

                    # Authors that lost books or series to an author corrected in ABS: old -> new.
                    moved_authors: dict[str, str] = {}

                    async def move_series_author(series_id: str, new_author_id: str) -> None:
                        """Re-file a series (and its books still under the old author) under the
                        author ABS now gives it, unless the mapping is locked or the new author
                        already has a series with the same name."""
                        info = series_info[series_id]
                        old_author_id = info["author_id"]
                        if old_author_id == new_author_id or info["locked"]:
                            return
                        if (new_author_id, info["norm"]) in series_by_key:
                            logger.warning("series %s not moved to author %s: that author already has a "
                                           "series with the same name", series_id, new_author_id)
                            return
                        await conn.execute(
                            "UPDATE series SET author_id = ?, updated_at = CURRENT_TIMESTAMP WHERE id = ?",
                            (new_author_id, series_id),
                        )
                        await conn.execute(
                            "UPDATE books SET author_id = ? WHERE series_id = ? AND author_id = ?",
                            (new_author_id, series_id, old_author_id),
                        )
                        key = series_by_key.pop((old_author_id, info["norm"]))
                        series_by_key[(new_author_id, info["norm"])] = key
                        for abs_id, (sid, _aid) in list(series_by_abs.items()):
                            if sid == series_id:
                                series_by_abs[abs_id] = (sid, new_author_id)
                        info["author_id"] = new_author_id
                        moved_authors[old_author_id] = new_author_id

                    # Track series assignments discovered via /series endpoint.
                    item_series_map: dict[str, tuple[str, str | None, str | None]] = {}
                    # Every ABS series an item is in (the first one is its primary series).
                    item_memberships: dict[str, list[tuple[str, str | None]]] = {}

                    for ser in raw_series:
                        abs_series_id = str(ser["id"])
                        ser_title = (ser.get("name") or "").strip() or "Untitled Series"
                        ser_books = ser.get("books") or []

                        primary_author_name = "Unknown Author"
                        primary_abs_author_id: str | None = None
                        # Every first author in the series, so a series with books by several
                        # authors is not moved back and forth between them.
                        ser_author_norms: set[str] = set()
                        for b in ser_books:
                            b_meta = (b.get("media") or {}).get("metadata") or {}
                            b_item = items_by_id.get(str(b.get("id") or ""))
                            b_authors = b_meta.get("authors")
                            if b_item is not None:
                                ser_author_norms.add(normalize_text(b_item["author_name"]))
                            elif isinstance(b_authors, list) and b_authors and isinstance(b_authors[0], dict):
                                ser_author_norms.add(normalize_text(b_authors[0].get("name") or ""))
                            elif b_meta.get("authorName"):
                                ser_author_norms.add(normalize_text(str(b_meta["authorName"]).split(",")[0]))
                        for b in ser_books:
                            b_id = str(b.get("id") or "")
                            b_meta = (b.get("media") or {}).get("metadata") or {}
                            b_authors = b_meta.get("authors")
                            meta_author_name: str | None = None
                            meta_abs_author_id: str | None = None
                            if isinstance(b_authors, list) and b_authors:
                                fa = b_authors[0] or {}
                                if isinstance(fa, dict):
                                    meta_author_name = (fa.get("name") or "").strip() or None
                                    meta_abs_author_id = fa.get("id") or None

                            if b_id in items_by_id:
                                primary_author_name = items_by_id[b_id]["author_name"]
                                primary_abs_author_id = items_by_id[b_id]["abs_author_id"] or meta_abs_author_id
                                break
                            if meta_author_name:
                                primary_author_name = meta_author_name
                                primary_abs_author_id = meta_abs_author_id
                                break
                            if b_meta.get("authorName"):
                                primary_author_name = str(b_meta["authorName"]).split(",")[0].strip()
                                break

                        ser_author_id = await resolve_or_upsert_author(
                            primary_author_name, primary_abs_author_id
                        )
                        local_series_id = await resolve_or_upsert_series(
                            ser_title, ser_author_id, abs_series_id
                        )
                        # An author corrected in ABS (e.g. two spellings merged): follow it, unless the
                        # series' current author still has a book in it.
                        current_author = series_info[local_series_id]["author_id"]
                        if current_author != ser_author_id and not (
                            author_norm_by_id.get(current_author, set()) & ser_author_norms
                        ):
                            await move_series_author(local_series_id, ser_author_id)

                        for b in ser_books:
                            b_id = str(b.get("id") or "")
                            if not b_id:
                                continue
                            b_meta = (b.get("media") or {}).get("metadata") or {}
                            seq = None
                            b_ser = b_meta.get("series")
                            if isinstance(b_ser, dict):
                                seq = b_ser.get("sequence")
                            elif isinstance(b_ser, list):
                                for entry in b_ser:
                                    if isinstance(entry, dict) and str(entry.get("id") or "") == abs_series_id:
                                        seq = entry.get("sequence")
                                        break
                            seq_str = str(seq).strip() if seq is not None and str(seq).strip() else None
                            if seq_str is None:
                                # What ABS really answers here: no list of series, only their names and
                                # numbers in one text (live, December 29, 2026).
                                seq_str = _number_in_series(str(b_meta.get("seriesName") or ""), ser_title)
                            item_series_map.setdefault(b_id, (local_series_id, ser_author_id, seq_str))
                            item_memberships.setdefault(b_id, []).append((local_series_id, seq_str))

                    # Index existing books for fast matching & ownership realignment.
                    cursor = await conn.execute(
                        """
                        SELECT id, series_id, author_id, title, normalized_title, sequence_num, manual_sequence,
                               asin, alt_asins_json, isbn, abs_item_id, ownership_status, source_provider
                        FROM books
                        """
                    )
                    book_rows = await cursor.fetchall()
                    await cursor.close()

                    book_by_abs: dict[str, aiosqlite.Row] = {}
                    book_by_asin: dict[str, aiosqlite.Row] = {}
                    book_by_series_key: dict[tuple[str, float, str], aiosqlite.Row] = {}
                    book_by_standalone_key: dict[tuple[str, str], aiosqlite.Row] = {}

                    for row in book_rows:
                        if row["abs_item_id"]:
                            book_by_abs[row["abs_item_id"]] = row
                        if row["asin"]:
                            book_by_asin[row["asin"]] = row
                        norm_t = row["normalized_title"]
                        if row["series_id"]:
                            seq_key = round(
                                float(
                                    row["manual_sequence"]
                                    if row["manual_sequence"] is not None
                                    else (row["sequence_num"] if row["sequence_num"] is not None else -1.0)
                                ),
                                2,
                            )
                            book_by_series_key[(row["series_id"], seq_key, norm_t)] = row
                        else:
                            book_by_standalone_key[(row["author_id"], norm_t)] = row

                    # A book holding the ASIN of another library item (left over from a mix-up): the
                    # item that carries it in ABS is the right one.
                    item_by_asin = {it["asin"]: it["abs_item_id"] for it in extracted_items if it["asin"]}
                    asins_seen = Counter(it["asin"] for it in extracted_items if it["asin"])
                    shared_asins = {asin for asin, times in asins_seen.items() if times > 1}
                    for asin, row in list(book_by_asin.items()):
                        own = items_by_id.get(row["abs_item_id"])
                        if (own is not None and row["source_provider"] == "abs" and own["asin"] != asin
                                and item_by_asin.get(asin, own["abs_item_id"]) != own["abs_item_id"]):
                            await conn.execute("UPDATE books SET asin = NULL WHERE id = ?", (row["id"],))
                            del book_by_asin[asin]

                    retitled = corrected = 0
                    returned_books: list[str] = []  # were ignored, are in the library again
                    # Items the tracker already knows go first: when one entry is split in two and
                    # relabelled, its book must have its new title before the new entry is matched.
                    for it in sorted(extracted_items, key=lambda i: i["abs_item_id"] not in book_by_abs):
                        abs_item_id = it["abs_item_id"]
                        author_id = await resolve_or_upsert_author(
                            it["author_name"], it["abs_author_id"]
                        )

                        series_id: str | None = None
                        seq_raw = it["sequence"]
                        if abs_item_id in item_series_map:
                            series_id, ser_author_id, map_seq = item_series_map[abs_item_id]
                            # The item's own first series is its main one, whatever order ABS lists
                            # its series in.
                            if it["series_name"]:
                                want = normalize_text(it["series_name"])
                                for member_id, member_seq in item_memberships.get(abs_item_id, []):
                                    if series_info[member_id]["norm"] == want:
                                        series_id, map_seq = member_id, member_seq
                                        break
                            if map_seq is not None:
                                seq_raw = map_seq
                            # Keep book's author_id aligned with item's author, while series uses ser_author_id.
                        elif it["series_name"]:
                            series_id = await resolve_or_upsert_series(
                                it["series_name"], author_id, it["abs_series_id"]
                            )

                        seq_num, is_omnibus, omni_start, omni_end = parse_sequence(seq_raw)
                        norm_title = normalize_text(it["title"]) or "untitled"
                        seq_key = round(seq_num if seq_num is not None else -1.0, 2)

                        matched_row = book_by_abs.get(abs_item_id)
                        if matched_row is None and it["asin"]:
                            matched_row = book_by_asin.get(it["asin"])
                        if matched_row is None and series_id is not None:
                            matched_row = book_by_series_key.get((series_id, seq_key, norm_title))
                        if matched_row is None and series_id is None:
                            matched_row = book_by_standalone_key.get((author_id, norm_title))

                        if matched_row is not None and matched_row["abs_item_id"] == abs_item_id:
                            row_id = matched_row["id"]
                            from_abs = matched_row["source_provider"] == "abs"
                            stale: set[str] = set()  # rows whose title or series key changed below
                            # Author corrected in ABS: books that came from ABS always follow it;
                            # a provider's book only when the item's ABS author changed since the
                            # last sync (a co-author listed first is not a correction).
                            prev_author = prev_author_by_item.get(abs_item_id)
                            if matched_row["author_id"] != author_id and (
                                from_abs or (prev_author is not None and prev_author != it["author_name"])
                            ):
                                await conn.execute("UPDATE books SET author_id = ? WHERE id = ?", (author_id, row_id))
                                moved_authors[matched_row["author_id"]] = author_id
                            # Number corrected in ABS: the numbers ABS gives the book in its main series,
                            # when none of them is the one stored (one set by hand stays). Compared with
                            # the book, not with the last sync, so one missed earlier is put right too.
                            # Two items with one ASIN take turns being this book, so their numbers say
                            # nothing until the ASINs are sorted out.
                            main_series = matched_row["series_id"]
                            listed = [seq for member, seq in item_memberships.get(abs_item_id, [])
                                      if member == main_series and parse_sequence(seq)[0] is not None]
                            if not listed and main_series == series_id and seq_num is not None:
                                listed = [seq_raw]
                            stored = matched_row["sequence_num"]
                            renumbered = bool(
                                from_abs and main_series is not None and listed and stored is not None
                                and matched_row["manual_sequence"] is None and it["asin"] not in shared_asins
                                and all(round(parse_sequence(seq)[0], 2) != round(stored, 2) for seq in listed)
                            )
                            if renumbered:
                                holder_id = await position_holder(
                                    conn, row_id, main_series, parse_sequence(listed[0])[0], norm_title)
                                if holder_id is not None:  # e.g. a second copy of the same book
                                    logger.warning("book %s keeps its old number: book %s in the library holds #%s",
                                                   row_id, holder_id, listed[0])
                                    renumbered = False
                            if renumbered:
                                await forget_wrong_match(conn, row_id, it["asin"])
                            # ASIN corrected in ABS: the book still has the one the item had before, or has
                            # one unrelated to the item's next to a wrong number. Any other difference is the
                            # matcher's (the US edition's ASIN on a UK copy) and stays.
                            old_asin, new_asin = matched_row["asin"], it["asin"]
                            if from_abs and old_asin != new_asin:
                                known = new_asin in _alt_asins(matched_row)
                                other_book = renumbered or matched_row["title"] != it["title"]
                                followed = old_asin is not None and old_asin == prev_asin_by_item.get(abs_item_id)
                                folded = None
                                if old_asin is None:
                                    if new_asin in book_by_asin:
                                        folded = await take_asin(conn, row_id, new_asin)
                                elif new_asin and followed and known and not other_book:
                                    await switch_edition_asin(conn, row_id, new_asin)
                                    folded = await take_asin(conn, row_id, new_asin)
                                elif (followed and (new_asin or other_book)) or (renumbered and new_asin and not known):
                                    folded = await replace_wrong_asin(conn, row_id, new_asin)
                                if folded is not None:
                                    corrected += 1
                                    stale |= {row_id, *folded}
                                    if old_asin and book_by_asin.get(old_asin) is matched_row:
                                        del book_by_asin[old_asin]
                                    holder = book_by_asin.get(new_asin) if new_asin else None
                                    if new_asin and (holder is None or holder["id"] in folded):
                                        book_by_asin[new_asin] = matched_row
                            # Title corrected in ABS: a book that came from ABS follows it. A missing
                            # copy already listed under the corrected title and position is the same
                            # book, so it is folded in first.
                            if from_abs and matched_row["title"] != it["title"]:
                                folded = await fold_same_position(conn, row_id, series_id, seq_num, norm_title)
                                stale |= {row_id, *folded}
                                for asin, row in list(book_by_asin.items()):
                                    if row["id"] in folded:
                                        book_by_asin[asin] = matched_row
                                try:
                                    await conn.execute(
                                        "UPDATE books SET title = ?, normalized_title = ? WHERE id = ?",
                                        (it["title"], norm_title, row_id),
                                    )
                                    retitled += 1
                                except sqlite3.IntegrityError:
                                    logger.warning("book %s keeps its old title: another book holds %r at that position",
                                                   row_id, it["title"])
                            # Main series changed in ABS: a series-less book takes its series; an ABS
                            # book moves when ABS gives it a series and no longer lists it in its old
                            # main series. A book ABS has no series for keeps the series the matcher
                            # placed it in (laptop test, December 20, 2026: "Sabotage" lost
                            # L.O.R.D.S #4 because ABS has no series on it).
                            current_ids = {m for m, _ in item_memberships.get(abs_item_id, [])}
                            if series_id is not None:
                                current_ids.add(series_id)
                            old_series = matched_row["series_id"]
                            if series_id is not None and series_id != old_series and (
                                old_series is None or (from_abs and old_series not in current_ids)
                            ):
                                stale.add(row_id)
                                # The old link stays as a secondary one (migration 009 trigger). If ABS
                                # had the book there it is ABS's to drop (the 3b rebuild below does);
                                # if the matcher put it there, it is kept as a provider link.
                                prev_name = prev_series_by_item.get(abs_item_id)
                                old_from_abs = old_series is not None and prev_name is not None and (
                                    normalize_text(prev_name) == series_info.get(old_series, {}).get("norm"))
                                # A missing copy of this book holding the new position is folded in, or
                                # each would block the other for good (Dragonsblood, December 27, 2026).
                                if from_abs:
                                    folded = await fold_same_position(conn, row_id, series_id, seq_num, norm_title)
                                    stale |= folded
                                    for asin, row in list(book_by_asin.items()):
                                        if row["id"] in folded:
                                            book_by_asin[asin] = matched_row
                                try:
                                    await conn.execute(
                                        """
                                        UPDATE books SET series_id = ?, sequence = ?, sequence_num = ?,
                                            manual_sequence = NULL, is_omnibus = ?, omnibus_start = ?, omnibus_end = ?,
                                            omnibus_locked = 0
                                        WHERE id = ?
                                        """,
                                        (series_id, seq_raw, seq_num, 1 if is_omnibus else 0, omni_start, omni_end,
                                         row_id),
                                    )
                                    if old_series is not None and not old_from_abs:
                                        await conn.execute(
                                            "UPDATE book_series SET source = 'provider' "
                                            "WHERE book_id = ? AND series_id = ? AND is_primary = 0",
                                            (row_id, old_series),
                                        )
                                except sqlite3.IntegrityError:
                                    logger.warning("book %s not moved to series %s: that position is taken",
                                                   row_id, series_id)
                            if renumbered:
                                new_raw = listed[0]
                                new_num, new_set, new_start, new_end = parse_sequence(new_raw)
                                cursor = await conn.execute(
                                    "SELECT normalized_title FROM books WHERE id = ?", (row_id,))
                                title_now = (await cursor.fetchone())["normalized_title"]
                                await cursor.close()
                                folded = await fold_same_position(conn, row_id, old_series, new_num, title_now)
                                stale |= {row_id, *folded}
                                for asin, row in list(book_by_asin.items()):
                                    if row["id"] in folded:
                                        book_by_asin[asin] = matched_row
                                try:
                                    await conn.execute(
                                        """
                                        UPDATE books SET sequence = ?, sequence_num = ?,
                                            is_omnibus = CASE WHEN omnibus_locked = 1 THEN is_omnibus ELSE ? END,
                                            omnibus_start = CASE WHEN omnibus_locked = 1 THEN omnibus_start ELSE ? END,
                                            omnibus_end = CASE WHEN omnibus_locked = 1 THEN omnibus_end ELSE ? END
                                        WHERE id = ?
                                        """,
                                        (new_raw, new_num, 1 if new_set else 0, new_start, new_end, row_id),
                                    )
                                    corrected += 1
                                except sqlite3.IntegrityError:
                                    logger.warning("book %s keeps its old number: another book holds %s",
                                                   row_id, new_raw)
                            if stale:
                                # Found under its new title and series from here on, so that a second
                                # copy joins this book instead of colliding with it.
                                for index in (book_by_series_key, book_by_standalone_key):
                                    for key in [k for k, row in index.items() if row["id"] in stale]:
                                        del index[key]
                                cursor = await conn.execute(
                                    "SELECT *, round(COALESCE(manual_sequence, sequence_num, -1.0), 2) AS seq_key "
                                    "FROM books WHERE id = ?", (row_id,))
                                now = await cursor.fetchone()
                                await cursor.close()
                                if now["series_id"]:
                                    book_by_series_key[(now["series_id"], now["seq_key"], now["normalized_title"])] = now
                                else:
                                    book_by_standalone_key.setdefault((now["author_id"], now["normalized_title"]), now)
                        if matched_row is not None:
                            prev_status = matched_row["ownership_status"]
                            # Ignored too: a book taken off the server (or ignored while missing)
                            # that is in the library now is owned, whatever was decided before.
                            new_status = (
                                "owned"
                                if prev_status in ("missing", "pending_ingest", "ignored")
                                else prev_status
                            )
                            if new_status != prev_status:
                                books_transitioned += 1
                                if prev_status == "ignored":
                                    returned_books.append(matched_row["id"])

                            can_set_asin = it["asin"] and it["asin"] not in book_by_asin
                            await conn.execute(
                                """
                                UPDATE books SET
                                    abs_item_id = ?,
                                    ownership_status = ?,
                                    pending_ingest_at = CASE WHEN ? = 'owned' THEN NULL ELSE pending_ingest_at END,
                                    asin = COALESCE(asin, ?),
                                    isbn = COALESCE(isbn, ?),
                                    publisher = COALESCE(publisher, ?),
                                    description = COALESCE(description, ?),
                                    -- "1" renumbered "1-3" in the library: kept, so that it wins over
                                    -- the range Audible lists.
                                    sequence = CASE WHEN ? = 1 AND omnibus_locked = 0 AND series_id IS ?
                                                         AND sequence_num = ? THEN ?
                                                    ELSE COALESCE(sequence, ?) END,
                                    sequence_num = COALESCE(sequence_num, ?),
                                    is_omnibus = CASE WHEN omnibus_locked = 0 AND ? = 1 THEN 1 ELSE is_omnibus END,
                                    omnibus_start = CASE WHEN omnibus_locked = 1 THEN omnibus_start
                                                         ELSE COALESCE(?, omnibus_start) END,
                                    omnibus_end = CASE WHEN omnibus_locked = 1 THEN omnibus_end
                                                       ELSE COALESCE(?, omnibus_end) END
                                WHERE id = ?
                                """,
                                (
                                    abs_item_id,
                                    new_status,
                                    new_status,
                                    it["asin"] if can_set_asin else None,
                                    it["isbn"],
                                    it["publisher"],
                                    it["description"],
                                    1 if is_omnibus else 0,
                                    series_id,
                                    seq_num,
                                    seq_raw,
                                    seq_raw,
                                    seq_num,
                                    1 if is_omnibus else 0,
                                    omni_start,
                                    omni_end,
                                    matched_row["id"],
                                ),
                            )
                            book_by_abs[abs_item_id] = matched_row
                            if can_set_asin and it["asin"]:
                                book_by_asin[it["asin"]] = matched_row
                        else:
                            new_book_id = str(uuid.uuid4())
                            can_set_asin = bool(it["asin"] and it["asin"] not in book_by_asin)
                            book_asin = it["asin"] if can_set_asin else None
                            await conn.execute(
                                """
                                INSERT INTO books (
                                    id, series_id, author_id, title, normalized_title,
                                    sequence, sequence_num, is_omnibus, omnibus_start, omnibus_end,
                                    asin, isbn, publisher, source_provider,
                                    release_status, ownership_status, match_confidence,
                                    abs_item_id, description
                                )
                                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'abs', 'released', 'owned', 'exact', ?, ?)
                                """,
                                (
                                    new_book_id,
                                    series_id,
                                    author_id,
                                    it["title"],
                                    norm_title,
                                    seq_raw,
                                    seq_num,
                                    1 if is_omnibus else 0,
                                    omni_start,
                                    omni_end,
                                    book_asin,
                                    it["isbn"],
                                    it["publisher"],
                                    abs_item_id,
                                    it["description"],
                                ),
                            )
                            stub = {
                                "id": new_book_id,
                                "series_id": series_id,
                                "author_id": author_id,
                                "title": it["title"],
                                "normalized_title": norm_title,
                                "sequence_num": seq_num,
                                "manual_sequence": None,
                                "asin": book_asin,
                                "alt_asins_json": None,
                                "isbn": it["isbn"],
                                "abs_item_id": abs_item_id,
                                "ownership_status": "owned",
                                "source_provider": "abs",
                            }
                            book_by_abs[abs_item_id] = stub  # type: ignore[assignment]
                            if book_asin:
                                book_by_asin[book_asin] = stub  # type: ignore[assignment]
                            if series_id is not None:
                                book_by_series_key[(series_id, seq_key, norm_title)] = stub  # type: ignore[assignment]
                            else:
                                book_by_standalone_key[(author_id, norm_title)] = stub  # type: ignore[assignment]
                            books_upserted += 1

                    # 3b. Secondary ABS series memberships (a book shelved in two series, e.g.
                    # "The Empire Trilogy" and "Riftwar Cycle [Publication Order]"). Rebuilt each
                    # run so a series removal in ABS drops the membership too.
                    synced_book_ids = [row["id"] for row in book_by_abs.values()]
                    for chunk_start in range(0, len(synced_book_ids), 500):
                        chunk = synced_book_ids[chunk_start:chunk_start + 500]
                        marks = ",".join("?" for _ in chunk)
                        await conn.execute(
                            f"DELETE FROM book_series WHERE source = 'abs' AND is_primary = 0 AND book_id IN ({marks})",
                            chunk,
                        )
                    # Two items can be one book here (the same ASIN, or the same title and number). When they
                    # give it different numbers in a series, which one is right is unknown.
                    numbers_given: dict[tuple[str, str], set[float]] = defaultdict(set)
                    for item_id, memberships in item_memberships.items():
                        if item_id in book_by_abs:
                            for member_series_id, member_seq in memberships:
                                if (number := parse_sequence(member_seq)[0]) is not None:
                                    numbers_given[(book_by_abs[item_id]["id"], member_series_id)].add(number)
                    for item_id, memberships in item_memberships.items():
                        book_row = book_by_abs.get(item_id)
                        if book_row is None:
                            continue
                        for member_series_id, member_seq in memberships:
                            if len(numbers_given[(book_row["id"], member_series_id)]) > 1:
                                member_seq = None
                            await conn.execute(
                                """
                                INSERT INTO book_series (book_id, series_id, sequence, sequence_num, is_primary, source)
                                VALUES (?, ?, ?, ?, 0, 'abs')
                                ON CONFLICT (book_id, series_id) DO UPDATE SET
                                    sequence = excluded.sequence, sequence_num = excluded.sequence_num
                                WHERE is_primary = 0 AND book_series.sequence_num IS NULL
                                  AND book_series.source <> 'manual' AND excluded.sequence_num IS NOT NULL
                                """,
                                (book_row["id"], member_series_id, member_seq, parse_sequence(member_seq)[0]),
                            )

                    # 3c. Authors left empty by an ABS author correction: carry "follow" over to the
                    # new author and remove the old one (an ignored author is kept, as a decision).
                    for old_author_id, new_author_id in moved_authors.items():
                        cursor = await conn.execute(
                            """
                            SELECT watch_new_series, ignored,
                                   EXISTS (SELECT 1 FROM books WHERE author_id = a.id)
                                   OR EXISTS (SELECT 1 FROM series WHERE author_id = a.id) AS in_use
                            FROM authors a WHERE id = ?
                            """,
                            (old_author_id,),
                        )
                        old = await cursor.fetchone()
                        await cursor.close()
                        if old is None or old["in_use"] or old["ignored"]:
                            continue
                        if old["watch_new_series"]:
                            await conn.execute(
                                "UPDATE authors SET watch_new_series = 1, updated_at = CURRENT_TIMESTAMP WHERE id = ?",
                                (new_author_id,),
                            )
                        await conn.execute("DELETE FROM authors WHERE id = ?", (old_author_id,))
                    if moved_authors or retitled or corrected:
                        await rebuild_search_index(conn)

                    # A box set that came back brings the volumes ignored with it.
                    for book_id in returned_books:
                        cursor = await conn.execute(
                            "SELECT bs.series_id FROM book_series bs JOIN books b ON b.id = bs.book_id "
                            "WHERE b.id = ? AND b.is_omnibus = 1", (book_id,))
                        returned_sets = [r["series_id"] for r in await cursor.fetchall()]
                        await cursor.close()
                        for returned_series in returned_sets:
                            await apply_omnibus_ownership(conn, returned_series, include_ignored=True)

                    # 3c. Books whose library item was deleted from ABS: removed on purpose (on the
                    # removal list) become ignored, the rest go back to missing.
                    vanished = await apply_vanished_items(conn, owned_item_ids)
                    if any(vanished.values()):
                        logger.info("library items gone from ABS: %s", vanished)

                    # 4. Expire pending_ingest older than 24 hours back to missing.
                    cursor = await conn.execute(
                        """
                        UPDATE books
                        SET ownership_status = 'missing', pending_ingest_at = NULL
                        WHERE ownership_status = 'pending_ingest'
                          AND pending_ingest_at IS NOT NULL
                          AND datetime(pending_ingest_at) <= datetime('now', '-24 hours')
                        """
                    )
                    pending_expired = cursor.rowcount
                    await cursor.close()

                    # 5. Hygiene issue counts & provider health / sync run completion.
                    hygiene_counts = await fetch_hygiene_counts(conn)

                    degraded_profiles = [
                        f"{p.display_name}: {p.error}"
                        for p in profile_statuses
                        if p.status != "healthy"
                    ]
                    error_summary = "; ".join(degraded_profiles) if degraded_profiles else None

                    await _record_provider_health(conn, "abs", "healthy", 200, error_summary)
                    await refresh_edition_coverage(conn)  # a newly owned edition covers the other one
                    await conn.execute(
                        """
                        UPDATE sync_runs
                        SET finished_at = ?, status = 'success', items_processed = ?, error_summary = ?
                        WHERE id = ?
                        """,
                        (_utc_now_iso(), len(extracted_items), error_summary, run_id),
                    )
                    await conn.commit()

                duration = time.perf_counter() - started_wall
                return ABSSyncResult(
                    run_id=run_id,
                    status="success",
                    duration_seconds=duration,
                    items_processed=len(extracted_items),
                    series_processed=len(raw_series),
                    authors_upserted=authors_upserted,
                    series_upserted=series_upserted,
                    books_upserted=books_upserted,
                    books_transitioned_owned=books_transitioned,
                    pending_ingest_expired=pending_expired,
                    profile_statuses=profile_statuses,
                    hygiene_counts=hygiene_counts,
                    rescan_triggered=rescan_triggered,
                    error_summary=error_summary,
                )

        except Exception as exc:
            http_status = exc.response.status_code if isinstance(exc, httpx.HTTPStatusError) else None
            err_msg = str(exc)
            logger.exception("ABS sync failed: %s", err_msg)
            await conn.rollback()  # the half-finished changes, before anything else is committed
            async with get_write_lock():
                await _record_provider_health(conn, "abs", "broken", http_status, err_msg)
                await conn.execute(
                    """
                    UPDATE sync_runs
                    SET finished_at = ?, status = 'failed', error_summary = ?
                    WHERE id = ?
                    """,
                    (_utc_now_iso(), err_msg, run_id),
                )
                await conn.commit()
            raise
