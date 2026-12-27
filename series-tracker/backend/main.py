"""FastAPI app (PLAN_V3 Session 4): API, scheduler and calendar feed in one single-worker process.

Run with ``uvicorn backend.main:app --host 0.0.0.0 --port 8790 --workers 1``. One worker matters:
the SQLite write lock and the scheduler both live in this process.
"""

from __future__ import annotations

import logging
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

import httpx
from fastapi import FastAPI
from fastapi.staticfiles import StaticFiles

from backend import login
from backend.api import availability, library, profiles, removals, system
from backend.auth import JWKSCache
from backend.config import PROJECT_DIR, Settings, get_settings
from backend.db import init_db, open_db
from backend.jobs import close_interrupted_runs, last_successful_runs
from backend.scheduler import JobRunner, build_scheduler
from backend.settings_store import effective_settings

logger = logging.getLogger(__name__)


def configure_logging() -> None:
    """Show the tracker's own INFO lines (sweep results, sign-ins, removals) in the container log.
    uvicorn sets up only its own loggers. The root logger stays at WARNING on purpose: httpx logs
    every request's URL at INFO, and Prowlarr's and SABnzbd's URLs carry their API keys."""
    log = logging.getLogger("backend")
    log.setLevel(logging.INFO)
    if not log.handlers:
        handler = logging.StreamHandler()
        handler.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(name)s: %(message)s"))
        log.addHandler(handler)
        log.propagate = False


def create_app(
    settings: Settings | None = None,
    *,
    start_scheduler: bool = True,
    transport: httpx.AsyncBaseTransport | None = None,
) -> FastAPI:
    """Build the app. Tests pass ``start_scheduler=False`` and a mock ``transport``."""
    cfg = settings or get_settings()

    @asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncIterator[None]:
        if start_scheduler:  # the real server; tests keep pytest's own log capture
            configure_logging()
        await init_db(cfg.db_path)
        if start_scheduler:
            async with open_db(cfg.db_path) as conn:
                if closed := await close_interrupted_runs(conn):
                    await conn.commit()
                    logger.warning("marked %d interrupted job run(s) failed", closed)
                eff = await effective_settings(conn, cfg)  # a DIGEST_CRON saved in the UI wins
                last_runs = await last_successful_runs(conn)
            scheduler = build_scheduler(eff, app.state.runner, last_runs)
            scheduler.start()
            app.state.scheduler = scheduler
        try:
            yield
        finally:
            for task in list(app.state.background):  # one-off syncs started by API calls
                task.cancel()
            scheduler = getattr(app.state, "scheduler", None)
            if scheduler is not None and scheduler.running:
                scheduler.shutdown(wait=False)

    app = FastAPI(title="Series Tracker", version="0.4.0", lifespan=lifespan,
                  docs_url="/api/docs", openapi_url="/api/openapi.json", redoc_url=None)
    app.state.settings = cfg
    app.state.transport = transport
    app.state.background = set()  # one-off tasks started by API calls (kept referenced until done)
    app.state.jwks = JWKSCache(transport)
    app.state.failed_logins = login.FailedLogins()
    app.state.runner = JobRunner(cfg)
    app.state.scheduler = None
    app.state.scheduler_enabled = start_scheduler
    app.middleware("http")(login.login_middleware)
    app.include_router(login.router)
    app.include_router(system.router)
    app.include_router(profiles.router)
    app.include_router(library.router)
    app.include_router(removals.router)
    app.include_router(availability.router)

    dist = PROJECT_DIR / "frontend" / "dist"
    if dist.is_dir():  # Session 5's built UI; the API works without it
        app.mount("/", StaticFiles(directory=dist, html=True), name="ui")
    return app


app = create_app()
