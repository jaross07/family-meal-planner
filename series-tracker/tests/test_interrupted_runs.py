from pathlib import Path

from backend.db import init_db, open_db
from backend.jobs import close_interrupted_runs


async def test_runs_cut_off_by_a_restart_are_marked_failed(tmp_path: Path) -> None:
    db = tmp_path / "tracker.db"
    await init_db(db)
    async with open_db(db) as conn:
        await conn.executemany(
            "INSERT INTO sync_runs (id, job_type, started_at, finished_at, status, error_summary) VALUES (?, ?, ?, ?, ?, ?)",
            [("cut", "catalog_sync", "2026-12-27 18:21:48", None, "running", None),
             ("ok", "catalog_sync", "2026-12-27 19:25:42", "2026-12-27 19:27:35", "success", None),
             ("bad", "abs_sync", "2026-12-27 07:00:00", "2026-12-27 07:00:39", "failed", "boom")])
        await conn.commit()
        assert await close_interrupted_runs(conn) == 1
        await conn.commit()
        cursor = await conn.execute("SELECT id, status, finished_at IS NOT NULL, error_summary FROM sync_runs ORDER BY id")
        rows = [tuple(r) for r in await cursor.fetchall()]
        await cursor.close()
        assert rows == [("bad", "failed", 1, "boom"),
                        ("cut", "failed", 1, "Interrupted: the tracker restarted while it ran"),
                        ("ok", "success", 1, None)]
        assert await close_interrupted_runs(conn) == 0
