"""Busy markers: files in the data folder that tell scripts/auto-deploy.sh a long job is running.

auto-deploy skips while any ``*.running`` file there is fresher than 30 minutes, so a deploy's
container restart doesn't cut the job off; an older one is a leftover from a crash and is ignored.
A marker is kept fresh for ``MAX_AGE_SECONDS`` at most, so a hung job can't hold up deploys for good.
"""
from __future__ import annotations

import asyncio
import contextlib
from datetime import datetime, timezone
from pathlib import Path
from typing import AsyncIterator

REFRESH_SECONDS = 300.0  # well inside auto-deploy's 30-minute window
MAX_AGE_SECONDS = 5 * 3600.0  # longer than any job's own time limit (jobs.CATALOG_SYNC_LIMIT_SECONDS)


def _touch(marker: Path) -> None:
    try:
        marker.write_text(datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ") + "\n")
    except OSError:
        pass  # best effort: a missing marker only means a deploy may restart the job


@contextlib.asynccontextmanager
async def running_marker(db_path: str | Path, name: str,
                         refresh: float = REFRESH_SECONDS,
                         max_age: float = MAX_AGE_SECONDS) -> AsyncIterator[Path]:
    """Keep ``<data folder>/<name>.running`` fresh while the block runs, for ``max_age`` seconds at
    most; remove it afterwards."""
    marker = Path(db_path).parent / f"{name}.running"
    _touch(marker)

    async def keep_fresh() -> None:
        loop = asyncio.get_running_loop()
        give_up = loop.time() + max_age
        while loop.time() < give_up:
            await asyncio.sleep(refresh)
            _touch(marker)

    task = asyncio.create_task(keep_fresh())
    try:
        yield marker
    finally:
        task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await task
        marker.unlink(missing_ok=True)
