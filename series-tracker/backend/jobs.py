"""Scheduled jobs (PLAN_V3 Session 4) and the registry the scheduler and the API both use.

Every job resolves the effective settings first (values rotated in the UI win over .env), runs,
and records itself in ``sync_runs`` where the plan has a job type for it.
"""

from __future__ import annotations

import asyncio
import json
import logging
import sqlite3
import uuid
from collections.abc import Awaitable, Callable
from dataclasses import asdict, is_dataclass
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

from backend import dispatcher
from backend.availability import sweep_usenet
from backend.busy import running_marker
from backend.catalog_sync import sync_catalog
from backend.config import Settings
from backend.db import get_write_lock, init_db, open_db
from backend.discovery import discover_new_series, scan_followed_narrators
from backend.events import queue_event
from backend.health import run_health_checks
from backend.mam import MamResult, rolling_search, scan_recent
from backend.matcher import refresh_release_status
from backend.settings_store import effective_settings
from backend.sync_abs import sync_abs_library
from backend.watch_link import refresh_standalones

logger = logging.getLogger(__name__)

BACKUP_PREFIX = "tracker-"
CORE_TABLES = ("authors", "series", "books", "owned_items")
MAX_ROW_DROP = 0.05
BACKUP_STALE_DAYS = 8
SNAPSHOT_STALE_DAYS = 2


def _utc_now() -> datetime:
    return datetime.now(timezone.utc)


def _fmt(ts: datetime) -> str:
    return ts.astimezone(timezone.utc).strftime("%Y-%m-%d %H:%M:%S")


def local_today(cfg: Settings) -> date:
    return datetime.now(ZoneInfo(cfg.TZ)).date()


async def resolve_settings(cfg: Settings) -> Settings:
    await init_db(cfg.db_path)
    async with open_db(cfg.db_path) as conn:
        return await effective_settings(conn, cfg)


async def _record_run(cfg: Settings, job_type: str, started: datetime, status: str, items: int,
                      error: str | None) -> None:
    async with open_db(cfg.db_path) as conn, get_write_lock():
        await conn.execute(
            """
            INSERT INTO sync_runs (id, job_type, started_at, finished_at, status, items_processed, error_summary)
            VALUES (?, ?, ?, ?, ?, ?, ?)
            """,
            (str(uuid.uuid4()), job_type, _fmt(started), _fmt(_utc_now()), status, items, error),
        )
        await conn.commit()


async def close_interrupted_runs(conn: Any) -> int:
    """At startup, mark runs still recorded as "running" failed: nothing runs before the scheduler
    starts, so they were cut off by the last restart (a deploy mid catalog sync, 2026-12-27) and would
    otherwise show as running for good. Returns how many were closed; the caller commits."""
    cursor = await conn.execute(
        "UPDATE sync_runs SET status = 'failed', finished_at = ?, "
        "error_summary = coalesce(error_summary, 'Interrupted: the tracker restarted while it ran') "
        "WHERE status = 'running'",
        (_fmt(_utc_now()),),
    )
    closed = cursor.rowcount or 0
    await cursor.close()
    return closed


async def last_successful_runs(conn: Any) -> dict[str, datetime]:
    """Latest successful finish per job type, for scheduling the first run after a restart."""
    cursor = await conn.execute(
        "SELECT job_type, max(finished_at) AS finished_at FROM sync_runs "
        "WHERE status = 'success' AND finished_at IS NOT NULL GROUP BY job_type"
    )
    rows = await cursor.fetchall()
    await cursor.close()
    out: dict[str, datetime] = {}
    for row in rows:
        try:
            out[row["job_type"]] = datetime.strptime(row["finished_at"], "%Y-%m-%d %H:%M:%S").replace(
                tzinfo=timezone.utc)
        except (TypeError, ValueError):
            continue
    return out


# -- jobs ---------------------------------------------------------------------------------------


async def job_abs_sync(cfg: Settings) -> dict[str, Any]:
    eff = await resolve_settings(cfg)
    result = await sync_abs_library(db_path=eff.db_path, settings=eff)
    return {"status": result.status, "items": result.items_processed}


async def job_health(cfg: Settings) -> dict[str, Any]:
    eff = await resolve_settings(cfg)
    results = await run_health_checks(db_path=eff.db_path, settings=eff)
    return {r.provider_name: r.status for r in results}


CATALOG_SYNC_MARKER = "catalog-sync"
# It normally takes 20 minutes to an hour. Past this it has hung: stop it, so it shows as failed,
# auto-deploy can go on and tomorrow's run can start.
CATALOG_SYNC_LIMIT_SECONDS = 4 * 3600.0


async def job_catalog_sync(cfg: Settings) -> dict[str, Any]:
    eff = await resolve_settings(cfg)
    started = _utc_now()
    # ~20 minutes: auto-deploy waits rather than restart the container mid-sync (2026-12-27).
    async with running_marker(eff.db_path, CATALOG_SYNC_MARKER):
        limit = asyncio.timeout(CATALOG_SYNC_LIMIT_SECONDS)
        try:
            async with limit:
                return await _catalog_sync(eff)
        except TimeoutError:
            if not limit.expired():
                raise
            error = f"Stopped: still running after {CATALOG_SYNC_LIMIT_SECONDS / 3600:g} hours"
            await _record_stopped_catalog_sync(eff, started, error)
            raise RuntimeError(error) from None


async def _record_stopped_catalog_sync(cfg: Settings, started: datetime, error: str) -> None:
    """Close the run the time limit cut off. It has no open row when the hang came after the series
    pass (the search for new series, say), so then the failure gets a row of its own."""
    async with open_db(cfg.db_path) as conn, get_write_lock():
        cursor = await conn.execute(
            "UPDATE sync_runs SET status = 'failed', finished_at = ?, error_summary = ? "
            "WHERE job_type = 'catalog_sync' AND status = 'running' AND started_at >= ?",
            (_fmt(_utc_now()), error, _fmt(started)),
        )
        closed = cursor.rowcount
        await cursor.close()
        await conn.commit()
    if not closed:
        await _record_run(cfg, "catalog_sync", _utc_now(), "failed", 0, error)


async def _catalog_sync(eff: Settings) -> dict[str, Any]:
    result = await sync_catalog(db_path=eff.db_path, settings=eff, today=local_today(eff))
    standalones = await refresh_standalones(db_path=eff.db_path, settings=eff, today=local_today(eff))
    discovery = await discover_new_series(db_path=eff.db_path, settings=eff, today=local_today(eff))
    new_series = list(dict.fromkeys([*standalones.new_series_ids, *discovery.new_series_ids]))
    if new_series:
        # Fill in a newly found series now rather than tomorrow, so it isn't listed with book 1 only.
        await sync_catalog(db_path=eff.db_path, settings=eff, today=local_today(eff), series_ids=new_series)
    return {"status": result.status, "series": result.series_processed, "failed": result.series_failed,
            "new_missing": result.new_missing, "discovery": _plain(discovery),
            "standalones": _plain(standalones)}


async def job_narrator_scan(cfg: Settings) -> dict[str, Any]:
    eff = await resolve_settings(cfg)
    started = _utc_now()
    result = await scan_followed_narrators(db_path=eff.db_path, settings=eff, today=local_today(eff))
    await _record_run(eff, "narrator_scan", started, "success" if not result.errors else "failed",
                      result.books_seen, "; ".join(result.errors)[:2000] or None)
    return _plain(result)


async def job_release_check(cfg: Settings, today: date | None = None) -> dict[str, Any]:
    """07:00 daily: move dates that arrived from upcoming to released, and alert for wanted books
    released today (one ``released_today`` per book and date)."""
    eff = await resolve_settings(cfg)
    started = _utc_now()
    today = today or local_today(eff)
    async with open_db(eff.db_path) as conn, get_write_lock():
        await refresh_release_status(conn, today)
        cursor = await conn.execute(
            "SELECT * FROM v_missing_books WHERE release_date = ?", (today.isoformat(),)
        )
        rows = list(await cursor.fetchall())
        await cursor.close()
        queued = 0
        for row in rows:
            if await queue_event(
                conn, "released_today",
                {"book_id": row["id"], "title": row["title"], "series": row["series_title"],
                 "sequence": row["wanted_sequence"], "release_date": row["release_date"], "author": row["author_name"]},
                book_id=row["id"], series_id=row["wanted_series_id"], release_date=row["release_date"],
            ):
                queued += 1
        await conn.commit()
    await _record_run(eff, "release_check", started, "success", queued, None)
    return {"released_today": queued}


async def job_flush(cfg: Settings) -> dict[str, Any]:
    eff = await resolve_settings(cfg)
    async with open_db(eff.db_path) as conn:
        result = await dispatcher.flush(conn, eff)
    return _plain(result)


async def job_digest(cfg: Settings) -> dict[str, Any]:
    eff = await resolve_settings(cfg)
    started = _utc_now()
    async with open_db(eff.db_path) as conn:
        result = await dispatcher.run_digest(conn, eff)
    await _record_run(eff, "digest", started, "failed" if result.failed or result.retrying else "success",
                      result.sent, "; ".join(result.errors) or None)
    return _plain(result)


async def job_usenet_sweep(cfg: Settings) -> dict[str, Any]:
    """Nightly: search Prowlarr's Usenet indexers for up to USENET_SWEEP_PER_NIGHT missing books."""
    eff = await resolve_settings(cfg)
    result = await sweep_usenet(eff.db_path, eff)
    # Counts only: /api/health shows job results without a sign-in. Titles and errors go to the log.
    if result.found_titles or result.stopped_early:
        logger.info("Usenet sweep: found %s; stopped early: %s", result.found_titles, result.stopped_early)
    return {"searched": result.searched, "found": result.found, "errors": result.errors,
            "stopped_early": result.stopped_early is not None, "skipped": result.skipped}


def _mam_summary(result: MamResult) -> dict[str, Any]:
    """Counts only: /api/health shows job results without a sign-in. Titles and errors go to the log."""
    if result.found_titles or result.stopped_early:
        logger.info("MyAnonamouse: found %s; stopped early: %s", result.found_titles, result.stopped_early)
    return {"searched": result.searched, "found": result.found, "uploads_seen": result.uploads_seen,
            "failed": result.failed, "truncated": result.truncated, "stopped_early": result.stopped_early is not None,
            "skipped": result.skipped}


async def job_mam_search(cfg: Settings) -> dict[str, Any]:
    """Half-hourly: the next few missing books of the slow MyAnonamouse search."""
    await init_db(cfg.db_path)
    return _mam_summary(await rolling_search(cfg.db_path, cfg))


async def job_mam_recent(cfg: Settings) -> dict[str, Any]:
    """Daily: match MyAnonamouse's new audiobook uploads against the missing books."""
    await init_db(cfg.db_path)
    return _mam_summary(await scan_recent(cfg.db_path, cfg))


def _snapshot_name(day: date) -> str:
    return f"{BACKUP_PREFIX}{day.strftime('%Y%m%d')}.db"


def _backup_sync(src: Path, dest: Path) -> None:
    """Online backup API: consistent under WAL, unlike copying tracker.db."""
    tmp = dest.with_suffix(".part")
    source = sqlite3.connect(src)
    try:
        target = sqlite3.connect(tmp)
        try:
            source.backup(target)
        finally:
            target.close()
    finally:
        source.close()
    tmp.replace(dest)


async def job_backup(cfg: Settings, today: date | None = None) -> dict[str, Any]:
    eff = await resolve_settings(cfg)
    started = _utc_now()
    today = today or local_today(eff)
    eff.backups_dir.mkdir(parents=True, exist_ok=True)
    dest = eff.backups_dir / _snapshot_name(today)
    try:
        await asyncio.to_thread(_backup_sync, eff.db_path, dest)
    except Exception as exc:
        await _record_run(eff, "backup", started, "failed", 0, f"{type(exc).__name__}: {exc}"[:500])
        raise
    cutoff = today - timedelta(days=eff.BACKUP_RETENTION_DAYS)
    pruned = 0
    for snap in eff.backups_dir.glob(f"{BACKUP_PREFIX}*.db"):
        snap_day = snapshot_day(snap)
        if snap_day is not None and snap_day < cutoff:
            snap.unlink()
            pruned += 1
    await _record_run(eff, "backup", started, "success", 1, None)
    return {"snapshot": dest.name, "pruned": pruned}


def newest_snapshot(cfg: Settings) -> Path | None:
    snaps = sorted(cfg.backups_dir.glob(f"{BACKUP_PREFIX}*.db")) if cfg.backups_dir.is_dir() else []
    return snaps[-1] if snaps else None


def _verify_sync(snapshot: Path, live: Path) -> tuple[bool, dict[str, Any], str | None]:
    counts: dict[str, Any] = {}
    snap = sqlite3.connect(f"file:{snapshot}?mode=ro", uri=True)
    try:
        integrity = snap.execute("PRAGMA integrity_check").fetchone()[0]
        snap_counts = {t: snap.execute(f"SELECT count(*) FROM {t}").fetchone()[0] for t in CORE_TABLES}
    finally:
        snap.close()
    db = sqlite3.connect(f"file:{live}?mode=ro", uri=True)
    try:
        live_counts = {t: db.execute(f"SELECT count(*) FROM {t}").fetchone()[0] for t in CORE_TABLES}
    finally:
        db.close()
    problems: list[str] = []
    if integrity != "ok":
        problems.append(f"integrity_check: {integrity}"[:200])
    for table in CORE_TABLES:
        counts[table] = {"snapshot": snap_counts[table], "live": live_counts[table]}
        if live_counts[table] and snap_counts[table] < live_counts[table] * (1 - MAX_ROW_DROP):
            problems.append(f"{table}: {snap_counts[table]} in snapshot vs {live_counts[table]} live")
    return integrity == "ok", counts, "; ".join(problems) or None


async def job_backup_verify(cfg: Settings) -> dict[str, Any]:
    eff = await resolve_settings(cfg)
    started = _utc_now()
    snapshot = newest_snapshot(eff)
    if snapshot is None:
        integrity_ok, counts, error, name = False, {}, "no snapshot found", "none"
    else:
        name = snapshot.name
        try:
            integrity_ok, counts, error = await asyncio.to_thread(_verify_sync, snapshot, eff.db_path)
        except sqlite3.Error as exc:
            integrity_ok, counts, error = False, {}, f"{type(exc).__name__}: {exc}"[:500]
    passed = error is None
    async with open_db(eff.db_path) as conn, get_write_lock():
        await conn.execute(
            """
            INSERT INTO backup_checks (snapshot_file, integrity_ok, row_counts_json, status, error_message)
            VALUES (?, ?, ?, ?, ?)
            """,
            (name, 1 if integrity_ok else 0, json.dumps(counts), "passed" if passed else "failed", error),
        )
        if not passed:
            await queue_event(conn, "backup_failed", {"snapshot_file": name, "error": error},
                              snapshot_file=f"{name}:{_fmt(started)}" if name == "none" else name)
        await conn.commit()
    await _record_run(eff, "backup_verify", started, "success" if passed else "failed", 1, error)
    return {"snapshot": name, "status": "passed" if passed else "failed", "error": error}


def snapshot_day(snapshot: Path) -> date | None:
    try:
        return datetime.strptime(snapshot.stem[len(BACKUP_PREFIX):], "%Y%m%d").date()
    except ValueError:
        return None


async def backup_status(conn: Any, cfg: Settings) -> dict[str, Any]:
    """Health-bar summary: red when the newest check failed or is older than 8 days, or when the
    nightly backup has not produced a snapshot for 2 days (a failing backup job shows before
    Sunday's check)."""
    cursor = await conn.execute("SELECT * FROM backup_checks ORDER BY id DESC LIMIT 1")
    row = await cursor.fetchone()
    await cursor.close()
    snapshot = newest_snapshot(cfg)
    snap_day = snapshot_day(snapshot) if snapshot else None
    snapshot_age = (local_today(cfg) - snap_day).days if snap_day else None
    snapshot_stale = snapshot_age is not None and snapshot_age > SNAPSHOT_STALE_DAYS
    base = {"newest_snapshot": snapshot.name if snapshot else None, "snapshot_age_days": snapshot_age}
    if row is None:
        return {"status": "red" if snapshot_stale else "unknown", "last_check": None, **base}
    checked = datetime.strptime(row["checked_at"], "%Y-%m-%d %H:%M:%S").replace(tzinfo=timezone.utc)
    age_days = (_utc_now() - checked).total_seconds() / 86400
    healthy = (row["status"] == "passed" and age_days <= BACKUP_STALE_DAYS and snapshot is not None
               and not snapshot_stale)
    return {
        "status": "ok" if healthy else "red",
        "last_check": row["checked_at"],
        "last_result": row["status"],
        "age_days": round(age_days, 1),
        "error": row["error_message"],
        **base,
    }


def _plain(value: Any) -> Any:
    return asdict(value) if is_dataclass(value) else value


JOBS: dict[str, Callable[[Settings], Awaitable[dict[str, Any]]]] = {
    "abs_sync": job_abs_sync,
    "health": job_health,
    "catalog_sync": job_catalog_sync,
    "release_check": job_release_check,
    "narrator_scan": job_narrator_scan,
    "digest": job_digest,
    "flush": job_flush,
    "backup": job_backup,
    "backup_verify": job_backup_verify,
    "usenet_sweep": job_usenet_sweep,
    "mam_search": job_mam_search,
    "mam_recent": job_mam_recent,
}
