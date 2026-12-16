"""Tests for Session 1: Config, DB schema/migrations, ABS sync, and verifier."""

from __future__ import annotations

import json
import time
import uuid
from pathlib import Path

import httpx
import pytest
from cryptography.fernet import Fernet

from backend.config import Settings
from backend.crypto import SettingsCryptoError, decrypt_secret, encrypt_secret
from backend.db import init_db, open_db
from backend.normalize import normalize_text, parse_sequence
from backend.sync_abs import sync_abs_library
from backend.verify_s1 import run_schema_smoke_test


def test_settings_env_parsing_and_defaults(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    db_file = tmp_path / "custom" / "tracker.db"
    monkeypatch.setenv("ABS_URL", "https://abs.example.com/audiobookshelf/")
    monkeypatch.setenv("ABS_API_TOKEN", "tok_admin")
    monkeypatch.setenv("ABS_LIBRARY_ID", "lib_123")
    monkeypatch.setenv("HARDCOVER_API_KEY", "hc_key")
    monkeypatch.setenv("GOOGLE_BOOKS_API_KEY", "gb_key")
    monkeypatch.setenv("AUDIBLE_REGIONS", "us,uk,au")
    monkeypatch.setenv("ALLOWED_LANGUAGES", "en")
    monkeypatch.setenv("WEBHOOK_URL", "https://ntfy.sh/topic")
    monkeypatch.setenv("NOTIFY_MODE", "DIGEST")
    monkeypatch.setenv("QUIET_HOURS", "22:00-07:00")
    monkeypatch.setenv("DIGEST_CRON", "0 8 * * SUN")
    monkeypatch.setenv("CALENDAR_TOKEN", "cal_tok")
    monkeypatch.setenv("SETTINGS_ENCRYPTION_KEY", Fernet.generate_key().decode())
    monkeypatch.setenv("CF_ACCESS_AUD", "aud_tag")
    monkeypatch.setenv("CF_ACCESS_TEAM_DOMAIN", "https://team.cloudflareaccess.com/")
    monkeypatch.setenv("API_WRITE_SECRET", "m2m_secret")
    monkeypatch.setenv("BACKUP_RETENTION_DAYS", "21")
    monkeypatch.setenv("TZ", "America/Los_Angeles")
    monkeypatch.setenv("SQLITE_DB_PATH", str(db_file))
    monkeypatch.setenv("PORT", "8795")
    monkeypatch.setenv("UNRELATED_MEALIE_VAR", "ignored")

    cfg = Settings(_env_file=None)
    assert cfg.ABS_URL == "https://abs.example.com/audiobookshelf"
    assert cfg.CF_ACCESS_TEAM_DOMAIN == "https://team.cloudflareaccess.com"
    assert cfg.NOTIFY_MODE == "digest"
    assert cfg.BACKUP_RETENTION_DAYS == 21
    assert cfg.PORT == 8795
    assert cfg.db_path == db_file
    assert cfg.covers_dir == db_file.parent / "covers"
    assert cfg.backups_dir == db_file.parent / "backups"
    assert cfg.audible_regions_list == ["us", "uk", "au"]
    assert cfg.allowed_languages_list == ["en"]
    assert cfg.has_abs_credentials is True


def test_crypto_roundtrip_and_errors() -> None:
    key = Fernet.generate_key().decode()
    token = encrypt_secret("my-secret-token", key)
    assert token != "my-secret-token"
    assert decrypt_secret(token, key) == "my-secret-token"

    with pytest.raises(SettingsCryptoError):
        encrypt_secret("x", "")
    with pytest.raises(SettingsCryptoError):
        decrypt_secret(token, Fernet.generate_key().decode())


def test_normalize_and_sequence_parser() -> None:
    assert normalize_text("J.R.R. Tolkien & Sons") == "j r r tolkien and sons"
    assert parse_sequence("1") == (1.0, False, None, None)
    assert parse_sequence("2.5") == (2.5, False, None, None)
    assert parse_sequence("1-3") == (1.0, True, 1.0, 3.0)
    assert parse_sequence("1 – 3") == (1.0, True, 1.0, 3.0)
    assert parse_sequence("Book One") == (None, False, None, None)


@pytest.mark.asyncio
async def test_schema_smoke_test_and_hygiene_and_dedupe(tmp_path: Path) -> None:
    counts = await run_schema_smoke_test()
    assert len(counts) == 17

    db_path = tmp_path / "hygiene.db"
    await init_db(db_path)
    # Second init_db should be idempotent.
    assert await init_db(db_path) == []

    async with open_db(db_path) as conn:
        await conn.executemany(
            "INSERT INTO owned_items (abs_item_id, title, author_name, series_name, sequence, asin) VALUES (?, ?, ?, ?, ?, ?)",
            [
                ("i1", "Book 1", "Author A", "Series A", "1", "ASIN1"),
                ("i2", "Book 2", "Author A", "Series A", "2", "ASIN1"),  # duplicate_asin
                ("i3", "Standalone", "Author B", None, None, None),     # missing_asin, missing_series
                ("i4", "Bad Seq", "Author C", "Series C", "Prologue", "ASIN4"),  # unparseable_sequence
            ],
        )
        cur = await conn.execute("SELECT issue, COUNT(*) AS c FROM v_abs_hygiene GROUP BY issue")
        hygiene = {r["issue"]: r["c"] for r in await cur.fetchall()}
        await cur.close()
        assert hygiene == {
            "duplicate_asin": 2,
            "missing_asin": 1,
            "missing_series": 1,
            "unparseable_sequence": 1,
        }

        # Verify notifications_log ON CONFLICT(dedupe_key) DO NOTHING
        await conn.execute(
            "INSERT INTO notifications_log (id, event_type, dedupe_key, payload) VALUES ('n1', 'digest', 'digest:2026-12-15', '{}')"
        )
        await conn.execute(
            """
            INSERT INTO notifications_log (id, event_type, dedupe_key, payload)
            VALUES ('n2', 'digest', 'digest:2026-12-15', '{}')
            ON CONFLICT(dedupe_key) DO NOTHING
            """
        )
        cur = await conn.execute("SELECT COUNT(*) FROM notifications_log")
        assert (await cur.fetchone())[0] == 1
        await cur.close()


@pytest.mark.asyncio
async def test_sync_abs_pagination_profiles_relink_and_pending_expiry(tmp_path: Path) -> None:
    enc_key = Fernet.generate_key().decode()
    db_path = tmp_path / "sync.db"
    await init_db(db_path)

    bad_profile_id = str(uuid.uuid4())
    watchlist_author_id = str(uuid.uuid4())
    watchlist_series_id = str(uuid.uuid4())
    locked_series_id = str(uuid.uuid4())
    pending_expired_book_id = str(uuid.uuid4())
    pending_fresh_book_id = str(uuid.uuid4())
    missing_book_id = str(uuid.uuid4())

    async with open_db(db_path) as conn:
        # Add a second profile with an invalid ABS token to test failure isolation.
        await conn.execute(
            "INSERT INTO app_settings (key, encrypted_value) VALUES (?, ?)",
            (f"ABS_PROFILE_TOKEN_{bad_profile_id}", encrypt_secret("bad_token", enc_key)),
        )
        await conn.execute(
            """
            INSERT INTO abs_profiles (id, display_name, token_setting_key, is_default, active)
            VALUES (?, 'Kids', ?, 0, 1)
            """,
            (bad_profile_id, f"ABS_PROFILE_TOKEN_{bad_profile_id}"),
        )
        # Pre-seed watchlist author & series with NULL abs IDs (alias match on author).
        await conn.execute(
            """
            INSERT INTO authors (id, name, normalized_name, abs_author_id, aliases_json)
            VALUES (?, 'W. Wight', 'w wight', NULL, '["Will Wight"]')
            """,
            (watchlist_author_id,),
        )
        await conn.execute(
            """
            INSERT INTO series (id, title, normalized_title, author_id, abs_series_id)
            VALUES (?, 'Cradle', 'cradle', ?, NULL)
            """,
            (watchlist_series_id, watchlist_author_id),
        )
        # Pre-seed a mapping_locked series that should NOT have abs_series_id overwritten.
        await conn.execute(
            """
            INSERT INTO series (id, title, normalized_title, author_id, abs_series_id, mapping_locked)
            VALUES (?, 'Locked Series', 'locked series', ?, NULL, 1)
            """,
            (locked_series_id, watchlist_author_id),
        )
        # Missing book that should transition to owned via ASIN match.
        await conn.execute(
            """
            INSERT INTO books (id, series_id, author_id, title, normalized_title, sequence, sequence_num, asin, source_provider, ownership_status)
            VALUES (?, ?, ?, 'Unsouled', 'unsouled', '1', 1.0, 'B076G8DVN6', 'audible', 'missing')
            """,
            (missing_book_id, watchlist_series_id, watchlist_author_id),
        )
        # Expired pending_ingest (> 24h) -> should revert to missing.
        await conn.execute(
            """
            INSERT INTO books (id, series_id, author_id, title, normalized_title, sequence, sequence_num, asin, source_provider, ownership_status, pending_ingest_at)
            VALUES (?, ?, ?, 'Soulsmith', 'soulsmith', '2', 2.0, 'B077', 'audible', 'pending_ingest', datetime('now', '-25 hours'))
            """,
            (pending_expired_book_id, watchlist_series_id, watchlist_author_id),
        )
        # Fresh pending_ingest (< 24h) -> should stay pending_ingest.
        await conn.execute(
            """
            INSERT INTO books (id, series_id, author_id, title, normalized_title, sequence, sequence_num, asin, source_provider, ownership_status, pending_ingest_at)
            VALUES (?, ?, ?, 'Blackflame', 'blackflame', '3', 3.0, 'B078', 'audible', 'pending_ingest', datetime('now', '-2 hours'))
            """,
            (pending_fresh_book_id, watchlist_series_id, watchlist_author_id),
        )
        await conn.commit()

    # Build 502 items to test multi-page pagination (limit=500 -> 2 pages).
    all_items = [
        {
            "id": "li_unsouled",
            "relPath": "Will Wight/Cradle/01 Unsouled",
            "addedAt": 1700000001000,
            "media": {
                "metadata": {
                    "title": "Unsouled",
                    "authorName": "Will Wight",
                    "seriesName": "Cradle #1",
                    "asin": "B076G8DVN6",
                }
            },
        },
        {
            "id": "li_locked_1",
            "relPath": "Will Wight/Locked Series/01 Test",
            "addedAt": 1700000002000,
            "media": {
                "metadata": {
                    "title": "Locked Book 1",
                    "authorName": "Will Wight",
                    "seriesName": "Locked Series #1",
                    "asin": "",
                }
            },
        },
    ]
    for idx in range(500):
        all_items.append(
            {
                "id": f"li_extra_{idx}",
                "relPath": f"Author {idx % 10}/Book {idx}",
                "addedAt": 1700000003000 + idx,
                "media": {
                    "metadata": {
                        "title": f"Extra Book {idx}",
                        "authorName": f"Author {idx % 10}",
                        "seriesName": f"Series {idx % 10} #{idx + 1}",
                        "asin": f"ASIN_{idx}",
                    }
                },
            }
        )

    series_payload = [
        {
            "id": "abs_ser_cradle",
            "name": "Cradle",
            "books": [
                {
                    "id": "li_unsouled",
                    "media": {
                        "metadata": {
                            "title": "Unsouled",
                            "authors": [{"id": "abs_aut_wight", "name": "Will Wight"}],
                            "series": {"id": "abs_ser_cradle", "name": "Cradle", "sequence": "1"},
                        }
                    },
                }
            ],
        },
        {
            "id": "abs_ser_locked",
            "name": "Locked Series",
            "books": [
                {
                    "id": "li_locked_1",
                    "media": {
                        "metadata": {
                            "title": "Locked Book 1",
                            "authors": [{"id": "abs_aut_wight", "name": "Will Wight"}],
                            "series": {"id": "abs_ser_locked", "name": "Locked Series", "sequence": "1"},
                        }
                    },
                }
            ],
        },
    ]

    def handler(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        auth = request.headers.get("Authorization", "")
        if path.endswith("/items"):
            page = int(request.url.params.get("page", "0"))
            limit = int(request.url.params.get("limit", "500"))
            chunk = all_items[page * limit : (page + 1) * limit]
            return httpx.Response(200, json={"results": chunk, "total": len(all_items), "limit": limit, "page": page})
        if path.endswith("/series"):
            return httpx.Response(200, json={"results": series_payload, "total": len(series_payload), "limit": 500, "page": 0})
        if path.endswith("/api/me"):
            if auth != "Bearer admin_tok":
                return httpx.Response(401, json={"error": "Unauthorized"})
            return httpx.Response(
                200,
                json={
                    "id": "usr_admin",
                    "username": "Ross",
                    "mediaProgress": [
                        {"libraryItemId": "li_unsouled", "progress": 0.75, "isFinished": False, "lastUpdate": 1700001000000},
                        {"libraryItemId": "li_other_library_podcast", "progress": 0.5, "isFinished": False, "lastUpdate": 1700001000000},
                    ],
                },
            )
        if path.endswith("/api/me/items-in-progress"):
            if auth != "Bearer admin_tok":
                return httpx.Response(401, json={"error": "Unauthorized"})
            return httpx.Response(
                200,
                json={
                    "libraryItems": [
                        {
                            "id": "li_unsouled",
                            "mediaProgress": {"progress": 0.80, "isFinished": False, "lastUpdate": 1700002000000},
                        }
                    ]
                },
            )
        return httpx.Response(404)

    settings = Settings(
        _env_file=None,
        ABS_URL="https://abs.local/audiobookshelf",
        ABS_API_TOKEN="admin_tok",
        ABS_LIBRARY_ID="lib_1",
        SETTINGS_ENCRYPTION_KEY=enc_key,
        SQLITE_DB_PATH=str(db_path),
    )

    result = await sync_abs_library(
        db_path=db_path,
        settings=settings,
        transport=httpx.MockTransport(handler),
    )

    assert result.status == "success"
    assert result.items_processed == 502
    assert result.books_transitioned_owned == 1
    assert result.pending_ingest_expired == 1
    assert result.hygiene_counts["missing_asin"] == 1
    assert len(result.profile_statuses) == 2

    by_name = {p.display_name: p for p in result.profile_statuses}
    assert by_name["Ross"].status == "healthy"
    assert by_name["Ross"].items_synced == 1
    assert by_name["Kids"].status == "degraded"

    async with open_db(db_path) as conn:
        # Watchlist author & series backfilled with ABS IDs.
        cur = await conn.execute("SELECT abs_author_id FROM authors WHERE id = ?", (watchlist_author_id,))
        assert (await cur.fetchone())["abs_author_id"] == "abs_aut_wight"
        await cur.close()

        cur = await conn.execute("SELECT abs_series_id FROM series WHERE id = ?", (watchlist_series_id,))
        assert (await cur.fetchone())["abs_series_id"] == "abs_ser_cradle"
        await cur.close()

        # Locked series was NOT overwritten.
        cur = await conn.execute("SELECT abs_series_id FROM series WHERE id = ?", (locked_series_id,))
        assert (await cur.fetchone())["abs_series_id"] is None
        await cur.close()

        # Ownership transitions & pending_ingest expiry.
        cur = await conn.execute(
            "SELECT id, ownership_status, abs_item_id FROM books WHERE id IN (?, ?, ?)",
            (missing_book_id, pending_expired_book_id, pending_fresh_book_id),
        )
        statuses = {r["id"]: r for r in await cur.fetchall()}
        await cur.close()
        assert statuses[missing_book_id]["ownership_status"] == "owned"
        assert statuses[missing_book_id]["abs_item_id"] == "li_unsouled"
        assert statuses[pending_expired_book_id]["ownership_status"] == "missing"
        assert statuses[pending_fresh_book_id]["ownership_status"] == "pending_ingest"

        # Profile progress saved for default profile, skipping non-owned podcast ID.
        cur = await conn.execute("SELECT abs_item_id, progress FROM profile_progress")
        prog_rows = await cur.fetchall()
        await cur.close()
        assert len(prog_rows) == 1
        assert prog_rows[0]["abs_item_id"] == "li_unsouled"
        assert prog_rows[0]["progress"] == pytest.approx(0.80)


@pytest.mark.asyncio
async def test_sync_abs_1770_items_under_5_seconds(tmp_path: Path) -> None:
    db_path = tmp_path / "perf.db"
    items = [
        {
            "id": f"li_{i}",
            "relPath": f"Author {i % 600}/Series {i % 300}/Book {i}",
            "addedAt": 1700000000000 + i,
            "media": {
                "metadata": {
                    "title": f"Book Title {i}",
                    "authorName": f"Author {i % 600}",
                    "seriesName": f"Series {i % 300} #{(i % 10) + 1}",
                    "asin": f"B0PERF{i:05d}",
                }
            },
        }
        for i in range(1770)
    ]

    def handler(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if path.endswith("/items"):
            page = int(request.url.params.get("page", "0"))
            limit = int(request.url.params.get("limit", "500"))
            chunk = items[page * limit : (page + 1) * limit]
            return httpx.Response(200, json={"results": chunk, "total": len(items), "limit": limit, "page": page})
        if path.endswith("/series"):
            return httpx.Response(200, json={"results": [], "total": 0, "limit": 500, "page": 0})
        if path.endswith("/api/me"):
            return httpx.Response(200, json={"id": "usr_1", "username": "Tester", "mediaProgress": []})
        if path.endswith("/api/me/items-in-progress"):
            return httpx.Response(200, json={"libraryItems": []})
        return httpx.Response(404)

    settings = Settings(
        _env_file=None,
        ABS_URL="https://abs.local/audiobookshelf",
        ABS_API_TOKEN="tok",
        ABS_LIBRARY_ID="lib_1",
        SQLITE_DB_PATH=str(db_path),
    )
    t0 = time.perf_counter()
    result = await sync_abs_library(db_path=db_path, settings=settings, transport=httpx.MockTransport(handler))
    elapsed = time.perf_counter() - t0
    assert result.items_processed == 1770
    assert elapsed < 5.0
