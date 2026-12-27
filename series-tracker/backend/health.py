"""Provider health probes: write ``provider_health`` and queue ``provider_degraded`` events."""

from __future__ import annotations

import asyncio
import json
import time
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

import aiosqlite
import httpx

from backend.config import Settings, get_settings
from backend.db import get_write_lock, init_db, open_db
from backend.mam import mam_health
from backend.providers import build_providers
from backend.providers.base import BaseProvider, HealthResult, require
from backend.providers.prowlarr import ProwlarrProvider
from backend.providers.sabnzbd import SABnzbdClient


def _utc_now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S")


class ABSHealthProvider(BaseProvider):
    """Probe the Audiobookshelf library with the admin token."""

    name = "abs"

    def __init__(self, settings: Settings, transport: httpx.AsyncBaseTransport | None = None, **kwargs: Any) -> None:
        super().__init__(transport, **kwargs)
        self.settings = settings
        host = urlsplit(settings.ABS_URL).hostname or ""
        self.ALLOWED_HOSTS = (host,) if host else ()

    async def health_check(self) -> HealthResult:
        if not self.settings.has_abs_credentials:
            return HealthResult(self.name, "broken", None, True, "ABS_URL, ABS_API_TOKEN and ABS_LIBRARY_ID must be set")

        async def probe() -> dict[str, Any]:
            payload = await self.get_json(
                f"{self.settings.ABS_URL}/api/libraries/{self.settings.ABS_LIBRARY_ID}",
                headers={"Authorization": f"Bearer {self.settings.ABS_API_TOKEN}"},
            )
            require(self.name, payload, "id", str)
            require(self.name, payload, "mediaType", str)
            return {"library": payload.get("name")}

        return await self._timed_probe(probe)


def download_providers(settings: Settings, transport: httpx.AsyncBaseTransport | None = None,
                       **kwargs: Any) -> dict[str, BaseProvider]:
    """Prowlarr and SABnzbd, each only when its URL is set (Usenet is optional)."""
    out: dict[str, BaseProvider] = {}
    if settings.PROWLARR_URL:
        out["prowlarr"] = ProwlarrProvider(settings.PROWLARR_URL, settings.PROWLARR_API_KEY,
                                           settings.prowlarr_categories_list, transport=transport, **kwargs)
    if settings.SABNZBD_URL:
        out["sabnzbd"] = SABnzbdClient(settings.SABNZBD_URL, settings.SABNZBD_API_KEY, settings.SABNZBD_CATEGORY,
                                       transport=transport, **kwargs)
    return out


async def record_provider_health(conn: aiosqlite.Connection, result: HealthResult) -> bool:
    """Upsert one ``provider_health`` row. Returns True when a provider_degraded event was queued.

    The event's dedupe key is ``degraded:{provider}:{last_healthy_at}``, so a provider that stays
    down (or moves from degraded to broken) raises one alert per outage episode.
    """
    now = _utc_now()
    cursor = await conn.execute(
        "SELECT last_healthy_at FROM provider_health WHERE provider_name = ?", (result.provider_name,)
    )
    row = await cursor.fetchone()
    await cursor.close()
    previous_healthy_at = row["last_healthy_at"] if row is not None else None
    last_healthy_at = now if result.is_healthy else previous_healthy_at

    await conn.execute(
        """
        INSERT INTO provider_health
            (provider_name, status, http_status, schema_valid, error_message, last_checked_at, last_healthy_at)
        VALUES (?, ?, ?, ?, ?, ?, ?)
        ON CONFLICT(provider_name) DO UPDATE SET
            status = excluded.status,
            http_status = excluded.http_status,
            schema_valid = excluded.schema_valid,
            error_message = excluded.error_message,
            last_checked_at = excluded.last_checked_at,
            last_healthy_at = excluded.last_healthy_at
        """,
        (
            result.provider_name,
            result.status,
            result.http_status,
            1 if result.schema_valid else 0,
            (result.error_message or None) and result.error_message[:1000],
            now,
            last_healthy_at,
        ),
    )

    if result.is_healthy:
        return False

    payload = {
        "provider": result.provider_name,
        "status": result.status,
        "http_status": result.http_status,
        "schema_valid": result.schema_valid,
        "error": result.error_message,
        "last_healthy_at": previous_healthy_at,
    }
    cursor = await conn.execute(
        """
        INSERT INTO notifications_log (id, provider_name, event_type, dedupe_key, payload)
        VALUES (?, ?, 'provider_degraded', ?, ?)
        ON CONFLICT(dedupe_key) DO NOTHING
        """,
        (
            str(uuid.uuid4()),
            result.provider_name,
            f"degraded:{result.provider_name}:{previous_healthy_at or 'never'}",
            json.dumps(payload),
        ),
    )
    queued = cursor.rowcount == 1
    await cursor.close()
    return queued


async def run_health_checks(
    db_path: str | Path | None = None,
    settings: Settings | None = None,
    transport: httpx.AsyncBaseTransport | None = None,
    include_abs: bool = True,
    provider_kwargs: dict[str, Any] | None = None,
    persist: bool = True,
) -> list[HealthResult]:
    """Probe ABS and every metadata provider concurrently, then persist the results.

    With ``persist=False`` nothing is written (used by ``verify_s2 --no-db``).
    """
    cfg = settings or get_settings()
    target = db_path or cfg.db_path
    if persist:
        await init_db(target)

    providers: dict[str, BaseProvider] = dict(build_providers(cfg, transport=transport, **(provider_kwargs or {})))
    if include_abs:
        providers = {"abs": ABSHealthProvider(cfg, transport=transport, **(provider_kwargs or {})), **providers}
        providers.update(download_providers(cfg, transport=transport, **(provider_kwargs or {})))

    async def _probe(provider: BaseProvider) -> HealthResult:
        started = time.perf_counter()
        try:
            result = await provider.health_check()
        except Exception as exc:  # a probe must never take the whole health run down
            result = HealthResult(provider.name, "broken", None, True, f"probe crashed: {exc!r}")
        if result.latency_ms is None:
            result.latency_ms = round((time.perf_counter() - started) * 1000, 1)
        return result

    try:
        results = list(await asyncio.gather(*(_probe(p) for p in providers.values())))
    finally:
        for provider in providers.values():
            await provider.aclose()

    if not persist:
        return results
    async with open_db(target) as conn:
        if include_abs and (mam := await mam_health(conn, cfg)) is not None:
            results.append(mam)
        async with get_write_lock():
            for result in results:
                await record_provider_health(conn, result)
            await conn.commit()
    return results
