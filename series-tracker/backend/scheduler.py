"""APScheduler wiring (PLAN_V3 Session 4), all in ``TZ`` (America/Los_Angeles).

| Job               | Schedule        |
| ----------------- | --------------- |
| abs_sync          | every 6h        |
| health            | every 6h (+15m) |
| catalog_sync      | every 24h       |
| release_check     | daily 07:00     |
| narrator_scan     | Mon 06:00       |
| digest            | DIGEST_CRON     |
| flush             | every 15 min    |
| backup            | daily 03:00     |
| backup_verify     | Sun 04:00       |
| usenet_sweep      | daily 03:05     |
| mam_search        | :10 and :40     |
| mam_recent        | daily 06:25     |

Each job runs at most once at a time (``max_instances=1``), missed runs are coalesced, and a
crashed job is logged without stopping the scheduler. The same runner backs
``POST /api/sync/trigger``, which refuses to start a job that is already running.
"""

from __future__ import annotations

import asyncio
import logging
from datetime import datetime, timedelta
from typing import Any
from zoneinfo import ZoneInfo

from apscheduler.schedulers.asyncio import AsyncIOScheduler
from apscheduler.triggers.cron import CronTrigger
from apscheduler.triggers.interval import IntervalTrigger

from backend.config import Settings
from backend.jobs import JOBS
from backend.settings_store import cron_trigger

logger = logging.getLogger(__name__)


class JobRunner:
    """Runs registry jobs one at a time per name and remembers the last outcome of each."""

    def __init__(self, cfg: Settings) -> None:
        self.cfg = cfg
        self.running: set[str] = set()
        self.last: dict[str, dict[str, Any]] = {}
        self._tasks: set[asyncio.Task[Any]] = set()

    async def run(self, name: str) -> dict[str, Any] | None:
        if name in self.running:
            logger.info("job %s already running; skipped", name)
            return None
        self.running.add(name)
        started = datetime.now(ZoneInfo(self.cfg.TZ))
        try:
            result = await JOBS[name](self.cfg)
            self.last[name] = {"started_at": started.isoformat(), "status": "success", "result": result}
            return result
        except Exception as exc:  # logged and surfaced in /api/health, never kills the scheduler
            logger.exception("job %s failed", name)
            self.last[name] = {"started_at": started.isoformat(), "status": "failed",
                               "error": f"{type(exc).__name__}: {exc}"[:500]}
            return None
        finally:
            self.running.discard(name)

    def start_background(self, name: str) -> bool:
        """Start a job now without waiting (API trigger). False when it is already running."""
        if name in self.running:
            return False
        task = asyncio.create_task(self.run(name))
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)
        return True


def _first_run(now: datetime, delay: timedelta, every: timedelta, last: datetime | None) -> datetime:
    """After a restart, wait for the interval to come round instead of re-running at once."""
    first = now + delay
    if last is not None:
        first = max(first, last.astimezone(now.tzinfo) + every)
    return first


def build_scheduler(cfg: Settings, runner: JobRunner,
                    last_runs: dict[str, datetime] | None = None) -> AsyncIOScheduler:
    """``last_runs`` maps a job type to its last successful finish (from ``sync_runs``), so a
    restart or deploy doesn't start a full catalog sync that ran an hour ago."""
    last_runs = last_runs or {}
    tz = ZoneInfo(cfg.TZ)
    scheduler = AsyncIOScheduler(timezone=tz, job_defaults={"coalesce": True, "max_instances": 1,
                                                            "misfire_grace_time": 3600})
    now = datetime.now(tz)

    def add(name: str, trigger: Any) -> None:
        scheduler.add_job(runner.run, trigger, args=[name], id=name, name=name, replace_existing=True)

    add("abs_sync", IntervalTrigger(hours=6, start_date=now + timedelta(minutes=1), timezone=tz))
    add("health", IntervalTrigger(hours=6, start_date=now + timedelta(minutes=15), timezone=tz))
    catalog_first = _first_run(now, timedelta(minutes=30), timedelta(hours=24), last_runs.get("catalog_sync"))
    add("catalog_sync", IntervalTrigger(hours=24, start_date=catalog_first, timezone=tz))
    add("release_check", CronTrigger(hour=7, minute=0, timezone=tz))
    add("narrator_scan", CronTrigger(day_of_week="mon", hour=6, minute=0, timezone=tz))
    add("digest", cron_trigger(cfg.DIGEST_CRON, timezone=tz))
    add("flush", IntervalTrigger(minutes=15, timezone=tz))
    # 03:00 so the VM backup at 03:15 (scripts/backup.sh) copies tonight's snapshot, not last night's.
    add("backup", CronTrigger(hour=3, minute=0, timezone=tz))
    add("backup_verify", CronTrigger(day_of_week="sun", hour=4, minute=0, timezone=tz))
    # Early in the VM's 03:00-04:59 no-deploy window, so an auto-deploy doesn't cut the sweep short
    # (100 searches 15 s apart take 30-90 minutes).
    add("usenet_sweep", CronTrigger(hour=3, minute=5, timezone=tz))
    # Clock times, not an interval: a restart must not start another run.
    add("mam_search", CronTrigger(minute="10,40", timezone=tz))
    add("mam_recent", CronTrigger(hour=6, minute=25, timezone=tz))
    return scheduler


def reschedule_digest(scheduler: AsyncIOScheduler, cfg: Settings, cron: str) -> None:
    """Apply a DIGEST_CRON changed in the UI without a restart."""
    scheduler.reschedule_job("digest", trigger=cron_trigger(cron, timezone=ZoneInfo(cfg.TZ)))
