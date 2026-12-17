"""Session 1 CLI verifier: schema smoke test and optional live ABS sync check."""

from __future__ import annotations

import argparse
import asyncio
import json
import sys
import tempfile
import uuid
from pathlib import Path

import httpx

from backend.config import get_settings
from backend.db import init_db, open_db
from backend.sync_abs import sync_abs_library

ALL_CORE_TABLES = [
    "schema_migrations",
    "app_settings",
    "provider_health",
    "abs_profiles",
    "authors",
    "series",
    "narrators",
    "books",
    "book_narrators",
    "release_date_history",
    "owned_items",
    "profile_progress",
    "notifications_log",
    "override_audit",
    "backup_checks",
    "sync_runs",
    "search_fts",
]


async def run_schema_smoke_test() -> dict[str, int]:
    """Create a temp DB, verify pragmas, insert & read one row in every table, view, and FTS5."""
    with tempfile.TemporaryDirectory(prefix="series_tracker_smoke_") as tmpdir:
        db_path = Path(tmpdir) / "smoke.db"
        applied = await init_db(db_path)
        if "001_init" not in applied:
            raise RuntimeError(f"Expected 001_init migration to apply, got {applied}")

        async with open_db(db_path) as conn:
            # Verify SQLite pragmas
            pragmas = {}
            for name in ("journal_mode", "foreign_keys", "synchronous", "busy_timeout"):
                cur = await conn.execute(f"PRAGMA {name};")
                row = await cur.fetchone()
                await cur.close()
                pragmas[name] = row[0]

            if str(pragmas["journal_mode"]).lower() != "wal":
                raise AssertionError(f"Expected WAL journal_mode, got {pragmas['journal_mode']}")
            if int(pragmas["foreign_keys"]) != 1:
                raise AssertionError(f"Expected foreign_keys=1, got {pragmas['foreign_keys']}")
            if int(pragmas["synchronous"]) != 1:
                raise AssertionError(f"Expected synchronous=NORMAL (1), got {pragmas['synchronous']}")
            if int(pragmas["busy_timeout"]) != 10000:
                raise AssertionError(f"Expected busy_timeout=10000, got {pragmas['busy_timeout']}")

            author_id = str(uuid.uuid4())
            series_id = str(uuid.uuid4())
            narrator_id = str(uuid.uuid4())
            book_id = str(uuid.uuid4())
            profile_id = str(uuid.uuid4())
            abs_item_id = "li_smoke_1"
            notif_id = str(uuid.uuid4())
            sync_id = str(uuid.uuid4())

            await conn.execute(
                "INSERT INTO app_settings (key, encrypted_value) VALUES ('TEST_KEY', 'enc_val')"
            )
            await conn.execute(
                "INSERT INTO provider_health (provider_name, status, http_status) VALUES ('abs', 'healthy', 200)"
            )
            await conn.execute(
                """
                INSERT INTO abs_profiles (id, display_name, abs_user_id, token_setting_key, is_default)
                VALUES (?, 'Smoke User', 'usr_smoke', 'ABS_API_TOKEN', 1)
                """,
                (profile_id,),
            )
            await conn.execute(
                """
                INSERT INTO authors (id, name, normalized_name, abs_author_id)
                VALUES (?, 'Will Wight', 'will wight', 'aut_smoke')
                """,
                (author_id,),
            )
            await conn.execute(
                """
                INSERT INTO series (id, title, normalized_title, author_id, abs_series_id)
                VALUES (?, 'Cradle', 'cradle', ?, 'ser_smoke')
                """,
                (series_id, author_id),
            )
            await conn.execute(
                """
                INSERT INTO narrators (id, name, normalized_name, followed)
                VALUES (?, 'Travis Baldree', 'travis baldree', 1)
                """,
                (narrator_id,),
            )
            await conn.execute(
                """
                INSERT INTO books (
                    id, series_id, author_id, title, normalized_title,
                    sequence, sequence_num, asin, source_provider,
                    release_status, ownership_status, abs_item_id
                )
                VALUES (?, ?, ?, 'Unsouled', 'unsouled', '1', 1.0, 'B076G8DVN6', 'abs', 'released', 'owned', ?)
                """,
                (book_id, series_id, author_id, abs_item_id),
            )
            await conn.execute(
                "INSERT INTO book_narrators (book_id, narrator_id) VALUES (?, ?)",
                (book_id, narrator_id),
            )
            await conn.execute(
                """
                INSERT INTO release_date_history (book_id, old_date, new_date, source_provider)
                VALUES (?, NULL, '2026-01-01', 'audible')
                """,
                (book_id,),
            )
            await conn.execute(
                """
                INSERT INTO owned_items (abs_item_id, title, author_name, series_name, sequence, asin)
                VALUES (?, 'Unsouled', 'Will Wight', NULL, 'Book One', NULL)
                """,
                (abs_item_id,),
            )
            await conn.execute(
                """
                INSERT INTO profile_progress (profile_id, abs_item_id, progress, is_finished, last_listened_at)
                VALUES (?, ?, 0.5, 0, 1700000000000)
                """,
                (profile_id, abs_item_id),
            )
            await conn.execute(
                """
                INSERT INTO notifications_log (id, book_id, series_id, narrator_id, event_type, dedupe_key, payload)
                VALUES (?, ?, ?, ?, 'new_announcement', ?, ?)
                """,
                (notif_id, book_id, series_id, narrator_id, f"new:{book_id}", json.dumps({"title": "Unsouled"})),
            )
            await conn.execute(
                """
                INSERT INTO override_audit (entity_type, entity_id, field, old_value, new_value, actor)
                VALUES ('series', ?, 'edition_preference', 'standard', 'both', 'smoke@example.com')
                """,
                (series_id,),
            )
            await conn.execute(
                """
                INSERT INTO backup_checks (snapshot_file, integrity_ok, row_counts_json, status)
                VALUES ('tracker-20261215.db', 1, '{"books": 1}', 'passed')
                """
            )
            await conn.execute(
                """
                INSERT INTO sync_runs (id, job_type, started_at, status, items_processed)
                VALUES (?, 'abs_sync', CURRENT_TIMESTAMP, 'success', 1)
                """,
                (sync_id,),
            )
            await conn.execute(
                """
                INSERT INTO search_fts (entity_type, entity_id, author_name, series_title, book_title, narrator, asin, isbn)
                VALUES ('book', ?, 'Will Wight', 'Cradle', 'Unsouled', 'Travis Baldree', 'B076G8DVN6', '')
                """,
                (book_id,),
            )
            await conn.commit()

            counts: dict[str, int] = {}
            for table in ALL_CORE_TABLES:
                cur = await conn.execute(f"SELECT COUNT(*) FROM {table}")
                row = await cur.fetchone()
                await cur.close()
                cnt = int(row[0])
                if cnt < 1:
                    raise AssertionError(f"Expected >= 1 row in {table}, found {cnt}")
                counts[table] = cnt

            cur = await conn.execute(
                "SELECT entity_id FROM search_fts WHERE search_fts MATCH 'Baldree'"
            )
            fts_row = await cur.fetchone()
            await cur.close()
            if fts_row is None or fts_row["entity_id"] != book_id:
                raise AssertionError("FTS5 MATCH query did not return expected book row")

            cur = await conn.execute("SELECT issue FROM v_abs_hygiene ORDER BY issue")
            hygiene_issues = {r["issue"] for r in await cur.fetchall()}
            await cur.close()
            expected_issues = {"missing_asin", "missing_series", "unparseable_sequence"}
            if not expected_issues.issubset(hygiene_issues):
                raise AssertionError(f"Expected hygiene issues {expected_issues}, got {hygiene_issues}")

            return counts


async def list_abs_libraries() -> int:
    """List libraries visible to ABS_API_TOKEN at ABS_URL (or origin root if subpath fails)."""
    settings = get_settings()
    if not settings.ABS_URL or not settings.ABS_API_TOKEN:
        print("[ABS LIBRARIES] ABS_URL and ABS_API_TOKEN must be set in .env")
        return 1

    headers = {"Authorization": f"Bearer {settings.ABS_API_TOKEN}"}
    candidates = [settings.ABS_URL]
    if settings.ABS_URL.endswith("/audiobookshelf"):
        candidates.append(settings.ABS_URL[: -len("/audiobookshelf")])
    else:
        candidates.append(f"{settings.ABS_URL}/audiobookshelf")

    async with httpx.AsyncClient(timeout=15.0) as client:
        for base in candidates:
            url = f"{base}/api/libraries"
            resp = await client.get(url, headers=headers)
            print(f"[ABS LIBRARIES] GET {url} -> {resp.status_code}")
            if resp.status_code == 200:
                libs = resp.json().get("libraries") or []
                for lib in libs:
                    print(
                        f"  - id={lib.get('id')} name={lib.get('name')!r} mediaType={lib.get('mediaType')}"
                    )
                return 0
    return 1


async def run_live_abs_check() -> int:
    """Run live ABS sync if credentials are configured; returns exit code."""
    settings = get_settings()
    if not settings.has_abs_credentials:
        print("[LIVE ABS] Skipped: ABS_URL / ABS_API_TOKEN / ABS_LIBRARY_ID not configured in .env")
        return 0

    print(f"[LIVE ABS] Syncing from {settings.ABS_URL} (library {settings.ABS_LIBRARY_ID}) -> {settings.db_path}")
    try:
        result = await sync_abs_library(settings=settings)
    except httpx.HTTPStatusError as exc:
        if exc.response.status_code == 404:
            print("[LIVE ABS] Received 404; probing /api/libraries to check base URL and library IDs:")
            await list_abs_libraries()
        raise
    print(
        f"[LIVE ABS] status={result.status} duration={result.duration_seconds:.3f}s "
        f"items={result.items_processed} series={result.series_processed} "
        f"authors_new={result.authors_upserted} series_new={result.series_upserted} "
        f"books_new={result.books_upserted} transitioned_owned={result.books_transitioned_owned} "
        f"pending_expired={result.pending_ingest_expired}"
    )
    for prof in result.profile_statuses:
        print(
            f"  [PROFILE] {prof.display_name} ({prof.profile_id}): "
            f"status={prof.status} items={prof.items_synced}"
            + (f" error={prof.error}" if prof.error else "")
        )
    print(f"  [HYGIENE] {json.dumps(result.hygiene_counts)}")
    if result.duration_seconds >= 5.0:
        print(f"[LIVE ABS] WARNING: Sync took {result.duration_seconds:.3f}s (>= 5.0s target)")
    return 0


async def main_async(
    smoke_only: bool = False,
    live_only: bool = False,
    list_libraries: bool = False,
) -> int:
    if list_libraries:
        return await list_abs_libraries()
    if not live_only:
        counts = await run_schema_smoke_test()
        print(f"[SMOKE] Passed all {len(counts)} tables, FTS5 MATCH, SQLite pragmas, and v_abs_hygiene.")
    if not smoke_only:
        return await run_live_abs_check()
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(description="Verify Session 1 schema and ABS sync")
    parser.add_argument("--smoke-only", action="store_true", help="Only run the temp-DB schema smoke test")
    parser.add_argument("--live-only", action="store_true", help="Only run live ABS sync check")
    parser.add_argument("--list-libraries", action="store_true", help="List ABS libraries visible to ABS_API_TOKEN")
    args = parser.parse_args()
    return asyncio.run(
        main_async(
            smoke_only=args.smoke_only,
            live_only=args.live_only,
            list_libraries=args.list_libraries,
        )
    )


if __name__ == "__main__":
    sys.exit(main())
