import asyncio
from pathlib import Path

import pytest

from backend import jobs
from backend.busy import running_marker
from backend.config import Settings
from backend.db import get_write_lock, open_db
from backend.scheduler import JobRunner


@pytest.mark.asyncio
async def test_marker_kept_fresh_and_removed(tmp_path: Path) -> None:
    db = tmp_path / "tracker.db"
    async with running_marker(db, "catalog-sync", refresh=0.01) as marker:
        assert marker == tmp_path / "catalog-sync.running" and marker.exists()
        first = marker.read_text()
        marker.write_text("old\n")
        await asyncio.sleep(0.05)
        assert marker.read_text() != "old\n" and marker.read_text()[:4] == first[:4]
    assert not marker.exists()


@pytest.mark.asyncio
async def test_marker_removed_when_the_job_fails(tmp_path: Path) -> None:
    with pytest.raises(RuntimeError):
        async with running_marker(tmp_path / "tracker.db", "catalog-sync"):
            raise RuntimeError("boom")
    assert list(tmp_path.glob("*.running")) == []


@pytest.mark.asyncio
async def test_marker_goes_stale_when_the_job_never_ends(tmp_path: Path) -> None:
    async with running_marker(tmp_path / "tracker.db", "catalog-sync", refresh=0.01, max_age=0.03) as marker:
        await asyncio.sleep(0.1)
        marker.write_text("old\n")
        await asyncio.sleep(0.05)
        assert marker.read_text() == "old\n"  # no longer refreshed: auto-deploy will ignore it


async def _runs(db: Path) -> list[tuple]:
    async with open_db(db) as conn:
        cursor = await conn.execute("SELECT job_type, status, finished_at IS NOT NULL, error_summary FROM sync_runs")
        rows = [tuple(r) for r in await cursor.fetchall()]
        await cursor.close()
        return rows


@pytest.mark.asyncio
@pytest.mark.parametrize("hangs_in", ["sync", "discovery"])
async def test_hung_catalog_sync_is_stopped_and_shown_as_failed(tmp_path: Path, monkeypatch, hangs_in: str) -> None:
    cfg = Settings(_env_file=None, SQLITE_DB_PATH=str(tmp_path / "tracker.db"))

    async def hung_sync(eff: Settings) -> None:
        async with open_db(eff.db_path) as conn, get_write_lock():
            if hangs_in == "sync":
                await conn.execute("INSERT INTO sync_runs (id, job_type, started_at, status) "
                                   "VALUES ('r', 'catalog_sync', datetime('now', '+1 second'), 'running')")
                await conn.commit()
            await asyncio.Event().wait()

    monkeypatch.setattr(jobs, "_catalog_sync", hung_sync)
    monkeypatch.setattr(jobs, "CATALOG_SYNC_LIMIT_SECONDS", 0.2)
    runner = JobRunner(cfg)
    assert await asyncio.wait_for(runner.run("catalog_sync"), 10) is None
    assert "Stopped: still running" in runner.last["catalog_sync"]["error"] and not runner.running
    assert list(tmp_path.glob("*.running")) == [] and not get_write_lock().locked()
    [(job, status, finished, error)] = await _runs(cfg.db_path)
    assert (job, status, finished) == ("catalog_sync", "failed", 1) and "Stopped" in error


@pytest.mark.asyncio
async def test_a_timeout_inside_the_sync_is_not_blamed_on_the_limit(tmp_path: Path, monkeypatch) -> None:
    async def slow_site(eff: Settings) -> None:
        raise TimeoutError("site")

    monkeypatch.setattr(jobs, "_catalog_sync", slow_site)
    with pytest.raises(TimeoutError, match="site"):
        await jobs.job_catalog_sync(Settings(_env_file=None, SQLITE_DB_PATH=str(tmp_path / "tracker.db")))
