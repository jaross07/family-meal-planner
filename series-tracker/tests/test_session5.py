"""Offline tests for Session 5: what the web UI needs from the API."""

from __future__ import annotations

import json
from datetime import datetime, timezone
from pathlib import Path

from backend.db import open_db
from backend.edition_coverage import refresh_edition_coverage
from backend.vm_backup_status import vm_backup_status
from tests.test_session4 import Upstream, make_client, make_settings, seeded


async def test_book_lists_say_when_another_edition_covers_the_book(tmp_path: Path) -> None:
    """The series drawer shows "Owned (other edition)" from covered_by_edition."""
    cfg = make_settings(tmp_path)
    ids = await seeded(cfg)
    async with open_db(cfg.db_path) as conn:
        cur = await conn.execute("SELECT id, author_id, series_id FROM books WHERE sequence = '3'")
        book = dict(await cur.fetchone())
        await cur.close()
        await conn.execute(
            "INSERT INTO books (id, series_id, author_id, title, normalized_title, sequence, sequence_num, edition_type, "
            "source_provider, ownership_status) VALUES ('drama-3', ?, ?, 'The Gate of the Feral Gods [Dramatized Adaptation]', "
            "'the gate of the feral gods dramatized adaptation', '3', 3, 'dramatized', 'audible', 'owned')",
            (book["series_id"], book["author_id"]),
        )
        await refresh_edition_coverage(conn)
        await conn.commit()
    _, client = await make_client(cfg, Upstream())
    async with client:
        detail = (await client.get(f"/api/series/{ids['series']}")).json()
        missing = (await client.get("/api/books/missing")).json()
    by_id = {b["id"]: b for b in detail["books"]}
    assert by_id[book["id"]]["covered_by_edition"] == 1 and by_id[book["id"]]["wanted"] == 0
    assert all("covered_by_edition" in b for b in missing)
    assert book["id"] not in {b["id"] for b in missing}


# -- VM backup status files (docs/BACKUP.md "Status files") ------------------------------------

NOW = datetime(2026, 12, 20, 18, 0, tzinfo=timezone.utc)


def _write(folder: Path, kind: str, **over: object) -> None:
    data = {"schema": 1, "kind": kind, "status": "ok", "message": "Backup completed.", "alerts": [],
            "started_at": "2026-12-20T11:15:02Z", "finished_at": "2026-12-20T11:15:11Z",
            "last_success_at": "2026-12-20T11:15:11Z", "stamp": "2026-12-20", "host": "vm"}
    if kind == "backup":
        data["local"] = {"path": "/home/ubuntu/backups/2026-12-20", "bytes": 46137344}
        data["offsite"] = {"dest": "r2:x", "status": "ok", "total_bytes": 1, "warn_bytes": 2, "max_bytes": 3,
                           "pruned_for_cap": []}
    data.update(over)
    (folder / f"{kind}.json").write_text(json.dumps(data), encoding="utf-8")


def test_vm_backup_status_levels(tmp_path: Path) -> None:
    assert vm_backup_status("")["configured"] is False
    assert vm_backup_status(str(tmp_path / "nope"), NOW)["level"] == "red"
    none_yet = vm_backup_status(str(tmp_path), NOW)
    assert none_yet["level"] == "unknown" and none_yet["backup"]["present"] is False

    _write(tmp_path, "backup")
    _write(tmp_path, "drill", finished_at="2026-12-14T12:30:00Z")
    ok = vm_backup_status(str(tmp_path), NOW)
    assert ok["level"] == "green" and ok["backup"]["offsite"]["status"] == "ok"
    assert "dest" not in ok["backup"]["offsite"]  # paths and remotes stay on the server

    _write(tmp_path, "backup", status="warning", alerts=["R2 usage above warn_bytes"])
    assert vm_backup_status(str(tmp_path), NOW)["level"] == "amber"

    _write(tmp_path, "backup", finished_at="2026-12-19T05:00:00Z")  # 37 hours: a missed night
    late = vm_backup_status(str(tmp_path), NOW)
    assert late["level"] == "red" and "overdue" in late["backup"]["alerts"][0]

    _write(tmp_path, "backup", status="failed")
    assert vm_backup_status(str(tmp_path), NOW)["backup"]["level"] == "red"

    _write(tmp_path, "backup")
    _write(tmp_path, "drill", finished_at="2026-12-11T12:30:00Z")  # 9 days
    assert vm_backup_status(str(tmp_path), NOW)["drill"]["level"] == "red"

    _write(tmp_path, "drill")
    assert vm_backup_status(str(tmp_path), NOW)["seedbox"] is None  # not set up: hidden, not red
    _write(tmp_path, "seedbox", seedbox={"databases": 3, "media_files": 10, "media_bytes": 5, "bucket_bytes": 9},
           offsite={"dest": "rclone:r2:x", "status": "ok", "total_bytes": 4, "warn_bytes": 3, "max_bytes": None,
                    "pruned_for_cap": []})
    _write(tmp_path, "seedbox-drill", finished_at="2026-12-01T00:00:00Z")
    both = vm_backup_status(str(tmp_path), NOW)
    assert both["seedbox"]["level"] == "green" and both["seedbox"]["seedbox"]["databases"] == 3
    assert both["seedbox"]["offsite"] == {"status": "ok", "total_bytes": 4, "warn_bytes": 3, "pruned_for_cap": []}
    assert both["seedbox-drill"]["level"] == "red" and both["level"] == "red"
    (tmp_path / "seedbox-drill.json").unlink()

    # The audiobook backup to B2 (docs/AUDIOBOOK_BACKUP.md): optional, with its own details.
    assert vm_backup_status(str(tmp_path), NOW)["audiobooks"] is None
    _write(tmp_path, "audiobooks", status="warning", alerts=["Not finished after 20h"],
           offsite={"dest": "b2-audiobooks-crypt:", "status": "ok", "total_bytes": 7, "warn_bytes": 8,
                    "max_bytes": None, "pruned_for_cap": []},
           audiobooks={"files": 900, "bytes": 10, "copied_files": 40, "copied_bytes": 5, "deleted_files": 0,
                       "complete": False, "extra": "x"})
    _write(tmp_path, "audiobooks-verify", finished_at="2026-11-25T18:00:00Z",
           verify={"files": 20, "bytes": 9, "differences": 0})
    books = vm_backup_status(str(tmp_path), NOW)
    assert books["audiobooks"]["level"] == "amber" and books["level"] == "amber"
    assert books["audiobooks"]["audiobooks"] == {"files": 900, "bytes": 10, "copied_files": 40, "copied_bytes": 5,
                                                 "deleted_files": 0, "complete": False}
    assert books["audiobooks-verify"]["level"] == "green"  # 25 days: fine for a monthly check
    assert books["audiobooks-verify"]["verify"] == {"files": 20, "bytes": 9, "differences": 0}
    _write(tmp_path, "audiobooks-verify", finished_at="2026-11-01T18:00:00Z")
    assert vm_backup_status(str(tmp_path), NOW)["audiobooks-verify"]["level"] == "red"  # a missed month
    # The second copy in B2: optional, nightly, and its size is shown.
    assert vm_backup_status(str(tmp_path), NOW)["b2-copy"] is None
    _write(tmp_path, "b2-copy", offsite={"dest": "b2:x/restic", "status": "ok", "total_bytes": 7, "warn_bytes": 8,
                                         "max_bytes": None, "pruned_for_cap": []})
    copy = vm_backup_status(str(tmp_path), NOW)["b2-copy"]
    assert copy["level"] == "green" and copy["offsite"]["total_bytes"] == 7
    _write(tmp_path, "b2-copy", finished_at="2026-12-01T00:00:00Z")
    assert vm_backup_status(str(tmp_path), NOW)["b2-copy"]["level"] == "red"
    (tmp_path / "b2-copy.json").unlink()
    (tmp_path / "audiobooks.json").unlink()
    (tmp_path / "audiobooks-verify.json").unlink()

    (tmp_path / "drill.json").write_text("{half a fi", encoding="utf-8")
    assert vm_backup_status(str(tmp_path), NOW)["drill"]["level"] == "red"
    _write(tmp_path, "drill", schema=2)
    assert "schema" in vm_backup_status(str(tmp_path), NOW)["drill"]["message"]


async def test_vm_backup_status_in_the_health_bar(tmp_path: Path) -> None:
    status_dir = tmp_path / "status"
    status_dir.mkdir()
    _write(status_dir, "backup", status="failed", message="R2 upload failed")
    cfg = make_settings(tmp_path, VM_BACKUP_STATUS_DIR=str(status_dir))
    _, client = await make_client(cfg, Upstream())
    async with client:
        health = (await client.get("/api/providers/health")).json()
        direct = (await client.get("/api/vm-backups/status")).json()
    assert health["vm_backup"]["level"] == "red" and health["vm_backup"]["backup"]["message"] == "R2 upload failed"
    assert direct["backup"]["level"] == "red" and direct["drill"]["present"] is False


async def test_slipped_badge_only_for_recent_and_unreleased_books(tmp_path: Path) -> None:
    """A slip shows on books not out yet or out in the last 3 months, not on old releases."""
    cfg = make_settings(tmp_path)
    ids = await seeded(cfg)
    async with open_db(cfg.db_path) as conn:
        cur = await conn.execute("SELECT id, sequence FROM books WHERE sequence IN ('2', '4')")
        books = {r["sequence"]: r["id"] for r in await cur.fetchall()}
        await cur.close()
        # Book 2: released years ago with a slip on record. Book 4: upcoming, slipped.
        await conn.execute("UPDATE books SET release_date = '2020-01-01', release_status = 'released' WHERE id = ?",
                           (books["2"],))
        await conn.execute("UPDATE books SET release_date = '2099-01-01', release_status = 'upcoming' WHERE id = ?",
                           (books["4"],))
        for book_id in books.values():
            await conn.execute("INSERT INTO release_date_history (book_id, old_date, new_date, source_provider) "
                               "VALUES (?, '2019-06-01', '2020-01-01', 'audible')", (book_id,))
        await conn.commit()
    _, client = await make_client(cfg, Upstream())
    async with client:
        detail = (await client.get(f"/api/series/{ids['series']}")).json()
        history = (await client.get(f"/api/books/{books['2']}/date-history")).json()
    slips = {b["id"]: b["slip_count"] for b in detail["books"]}
    assert slips[books["2"]] == 0 and slips[books["4"]] >= 1
    assert history["slip_count"] >= 1  # the full history is still there


async def test_changes_from_other_sites_are_refused(tmp_path: Path) -> None:
    """A form on another site can't use the browser's Access cookie to make changes."""
    from tests.test_session4 import M2M

    cfg = make_settings(tmp_path)
    _, client = await make_client(cfg, Upstream())
    async with client:
        for site in ("cross-site", "same-site"):
            resp = await client.post("/api/narrators/nobody/follow", json={}, headers={**M2M, "Sec-Fetch-Site": site})
            assert resp.status_code == 403
        # Past the check: the narrator just doesn't exist.
        ok = await client.post("/api/narrators/nobody/follow", json={}, headers={**M2M, "Sec-Fetch-Site": "same-origin"})
        assert ok.status_code == 404


async def test_watch_an_author_for_new_series_from_the_series_views(tmp_path: Path) -> None:
    from tests.test_session4 import M2M

    cfg = make_settings(tmp_path)
    ids = await seeded(cfg)
    _, client = await make_client(cfg, Upstream())
    async with client:
        before = (await client.get(f"/api/series/{ids['series']}")).json()
        assert before["author_watch_new_series"] == 0
        resp = await client.put("/api/authors/bulk", headers=M2M,
                                json={"ids": [before["author_id"]], "changes": {"watch_new_series": True}})
        assert resp.status_code == 200
        after = (await client.get(f"/api/series/{ids['series']}")).json()
        listed = (await client.get("/api/series")).json()
    assert after["author_watch_new_series"] == 1
    assert listed[0]["author_watch_new_series"] == 1
