"""Settings stored in ``app_settings`` (Fernet-encrypted) layered over the .env values.

Every key the UI may set is listed in :data:`SETTING_KEYS`. Secret values are write-only: the API
returns metadata (configured, source, last_verified_at) and never the value. A handful of
non-secret preferences (notification mode, quiet hours, digest schedule) are returned as values
so the Notifications panel can show them.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Any

import aiosqlite

from backend.config import Settings
from backend.crypto import SettingsCryptoError, decrypt_secret, encrypt_secret


@dataclass(frozen=True)
class SettingKey:
    key: str
    secret: bool
    description: str


SETTING_KEYS: dict[str, SettingKey] = {
    k.key: k
    for k in (
        SettingKey("ABS_API_TOKEN", True, "Default Audiobookshelf profile token"),
        SettingKey("HARDCOVER_API_KEY", True, "Hardcover GraphQL token"),
        SettingKey("GOOGLE_BOOKS_API_KEY", True, "Google Books API key"),
        SettingKey("ABS_COMMUNITY_AUTH", True, "Token for the hosted ABS community providers"),
        SettingKey("WEBHOOK_URL", True, "ntfy / Discord / Pushover webhook URL"),
        SettingKey("NOTIFY_MODE", False, "instant | digest | hybrid"),
        SettingKey("QUIET_HOURS", False, "HH:MM-HH:MM local time, empty disables"),
        SettingKey("DIGEST_CRON", False, "Cron expression for the digest"),
    )
}

_QUIET_RE = re.compile(r"^\s*$|^([01]\d|2[0-3]):[0-5]\d-([01]\d|2[0-3]):[0-5]\d$")


def validate_setting(key: str, value: str) -> str:
    """Normalize a value for ``key`` or raise ValueError with a user-facing message."""
    value = (value or "").strip()
    if key == "NOTIFY_MODE":
        value = value.lower()
        if value not in ("instant", "digest", "hybrid"):
            raise ValueError("NOTIFY_MODE must be instant, digest or hybrid")
    elif key == "QUIET_HOURS":
        if not _QUIET_RE.match(value):
            raise ValueError("QUIET_HOURS must look like 22:00-07:00, or be empty")
    elif key == "DIGEST_CRON":
        from apscheduler.triggers.cron import CronTrigger

        try:
            CronTrigger.from_crontab(value)
        except ValueError as exc:
            raise ValueError(f"DIGEST_CRON is not a valid cron expression: {exc}") from exc
    elif key == "WEBHOOK_URL":
        if value and not value.startswith("https://"):
            raise ValueError("WEBHOOK_URL must be an https:// URL")
    elif not value:
        raise ValueError(f"{key} must not be empty")
    return value


async def stored_values(conn: aiosqlite.Connection, cfg: Settings) -> dict[str, str]:
    """Decrypt every known key stored in app_settings. Undecryptable rows are skipped."""
    cursor = await conn.execute("SELECT key, encrypted_value FROM app_settings")
    rows = await cursor.fetchall()
    await cursor.close()
    values: dict[str, str] = {}
    for row in rows:
        if row["key"] not in SETTING_KEYS:
            continue
        try:
            values[row["key"]] = decrypt_secret(row["encrypted_value"], cfg.SETTINGS_ENCRYPTION_KEY)
        except SettingsCryptoError:
            continue
    return values


async def effective_settings(conn: aiosqlite.Connection, cfg: Settings) -> Settings:
    """``cfg`` with values rotated in the UI taking precedence over .env."""
    overrides = await stored_values(conn, cfg)
    if not overrides:
        return cfg
    return cfg.model_copy(update=overrides)


async def save_setting(conn: aiosqlite.Connection, cfg: Settings, key: str, value: str, verified: bool) -> None:
    encrypted = encrypt_secret(value, cfg.SETTINGS_ENCRYPTION_KEY)
    await conn.execute(
        """
        INSERT INTO app_settings (key, encrypted_value, updated_at, last_verified_at)
        VALUES (?, ?, CURRENT_TIMESTAMP, CASE WHEN ? THEN CURRENT_TIMESTAMP END)
        ON CONFLICT(key) DO UPDATE SET encrypted_value = excluded.encrypted_value,
            updated_at = CURRENT_TIMESTAMP, last_verified_at = excluded.last_verified_at
        """,
        (key, encrypted, 1 if verified else 0),
    )


async def settings_metadata(conn: aiosqlite.Connection, cfg: Settings) -> list[dict[str, Any]]:
    cursor = await conn.execute("SELECT key, updated_at, last_verified_at FROM app_settings")
    rows = {r["key"]: r for r in await cursor.fetchall()}
    await cursor.close()
    stored = await stored_values(conn, cfg)
    out: list[dict[str, Any]] = []
    for spec in SETTING_KEYS.values():
        env_value = getattr(cfg, spec.key, "") or ""
        source = "db" if spec.key in stored else ("env" if env_value else "none")
        item: dict[str, Any] = {
            "key": spec.key,
            "description": spec.description,
            "secret": spec.secret,
            "configured": source != "none",
            "source": source,
            "updated_at": rows[spec.key]["updated_at"] if spec.key in rows else None,
            "last_verified_at": rows[spec.key]["last_verified_at"] if spec.key in rows else None,
        }
        if not spec.secret:
            item["value"] = stored.get(spec.key, env_value)
        out.append(item)
    return out
