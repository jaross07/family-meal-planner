"""Application configuration loaded via pydantic-settings."""

from __future__ import annotations

import os
from functools import lru_cache
from pathlib import Path
from typing import Literal

from pydantic import Field, field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

PROJECT_DIR = Path(__file__).resolve().parent.parent
REPO_ROOT = PROJECT_DIR.parent


def _default_sqlite_db_path() -> str:
    """Use /data/tracker.db in containers when /data exists; local data/ on Windows/dev."""
    if os.name != "nt" and Path("/data").is_dir():
        return "/data/tracker.db"
    return str(PROJECT_DIR / "data" / "tracker.db")


def _default_backup_status_dir() -> str:
    """The VM backup's status folder, mounted read-only at /backup-status in the container."""
    return "/backup-status" if Path("/backup-status").is_dir() else ""


class Settings(BaseSettings):
    """Environment-backed configuration matching Section 3 of PLAN_V3.md."""

    model_config = SettingsConfigDict(
        env_file=(str(REPO_ROOT / ".env"), str(PROJECT_DIR / ".env")),
        env_file_encoding="utf-8",
        extra="ignore",
        case_sensitive=False,
    )

    # Audiobookshelf
    ABS_URL: str = ""
    ABS_API_TOKEN: str = ""
    ABS_LIBRARY_ID: str = ""

    # Upstream metadata providers
    HARDCOVER_API_KEY: str = ""
    GOOGLE_BOOKS_API_KEY: str = ""
    ABS_COMMUNITY_AUTH: str = ""  # token for the hosted abs-agg providers; empty skips them
    AUDIBLE_REGIONS: str = "us,uk"
    ALLOWED_LANGUAGES: str = "en"

    # Usenet availability (Phase 2): search through Prowlarr, send to SABnzbd (admins only)
    PROWLARR_URL: str = ""
    PROWLARR_API_KEY: str = ""
    PROWLARR_CATEGORIES: str = "3030,7000"  # Newznab Audio > Audiobook, and Books (only audio releases are kept)
    SABNZBD_URL: str = ""
    SABNZBD_API_KEY: str = ""
    SABNZBD_CATEGORY: str = "audiobooks"
    # The nightly sweep searches at most this many missing books (indexers cap API calls per day),
    # never-checked first, then the oldest check; 0 turns the sweep off. A book is not searched
    # again by the sweep within USENET_RECHECK_DAYS.
    USENET_SWEEP_PER_NIGHT: int = Field(default=100, ge=0, le=1000)
    USENET_RECHECK_DAYS: int = Field(default=7, ge=1, le=365)

    # MyAnonamouse search (backend/mam.py), link only. MAM_ID is a session made for the tracker alone,
    # tied to the VM's IP; saving it in Settings > Keys is enough. Empty turns the feature off.
    MAM_ID: str = ""
    MAM_PASS_DAYS: int = Field(default=28, ge=7, le=365)  # days to search every missing book once
    MAM_SEARCHES_PER_DAY: int = Field(default=100, ge=1, le=200)  # hard limit, all requests together

    # Notifications & digest schedule
    WEBHOOK_URL: str = ""
    NOTIFY_MODE: Literal["instant", "digest", "hybrid"] = "hybrid"
    QUIET_HOURS: str = "22:00-07:00"
    DIGEST_CRON: str = "0 8 * * SUN"

    # Security & encryption
    CALENDAR_TOKEN: str = ""
    SETTINGS_ENCRYPTION_KEY: str = ""
    CF_ACCESS_AUD: str = ""
    CF_ACCESS_TEAM_DOMAIN: str = ""
    API_WRITE_SECRET: str = ""
    # Sign-in page (backend/login.py): people sign in with their Audiobookshelf account.
    LOGIN_REQUIRED: bool = True
    LOGIN_ALLOWED_TYPES: str = "root,admin,user"  # ABS user types that may sign in (not guest)
    LOGIN_ALLOWED_USERS: str = ""  # optional comma list of ABS usernames; empty = any allowed type
    LOGIN_SESSION_DAYS: int = Field(default=30, ge=1, le=365)

    # Storage & runtime
    BACKUP_RETENTION_DAYS: int = Field(default=14, ge=1)
    TZ: str = "America/Los_Angeles"
    SQLITE_DB_PATH: str = Field(default_factory=_default_sqlite_db_path)
    PORT: int = Field(default=8790, ge=1, le=65535)
    # Folder with the VM backup's backup.json / drill.json (docs/BACKUP.md); empty hides it.
    VM_BACKUP_STATUS_DIR: str = Field(default_factory=_default_backup_status_dir)

    @field_validator("ABS_URL", "CF_ACCESS_TEAM_DOMAIN", "PROWLARR_URL", "SABNZBD_URL", mode="before")
    @classmethod
    def _strip_trailing_slash(cls, value: object) -> str:
        if value is None:
            return ""
        return str(value).strip().rstrip("/")

    @field_validator("MAM_ID", mode="before")
    @classmethod
    def _bare_cookie(cls, value: object) -> str:
        return str(value or "").strip().removeprefix("mam_id=").rstrip(";")

    @field_validator("NOTIFY_MODE", mode="before")
    @classmethod
    def _normalize_notify_mode(cls, value: object) -> str:
        if value is None or str(value).strip() == "":
            return "hybrid"
        return str(value).strip().lower()

    @property
    def db_path(self) -> Path:
        return Path(self.SQLITE_DB_PATH)

    @property
    def data_dir(self) -> Path:
        return self.db_path.parent

    @property
    def covers_dir(self) -> Path:
        return self.data_dir / "covers"

    @property
    def backups_dir(self) -> Path:
        return self.data_dir / "backups"

    @property
    def audible_regions_list(self) -> list[str]:
        return [r.strip().lower() for r in self.AUDIBLE_REGIONS.split(",") if r.strip()]

    @property
    def allowed_languages_list(self) -> list[str]:
        return [lang.strip().lower() for lang in self.ALLOWED_LANGUAGES.split(",") if lang.strip()]

    @property
    def login_allowed_types(self) -> set[str]:
        return {t.strip().lower() for t in self.LOGIN_ALLOWED_TYPES.split(",") if t.strip()}

    @property
    def login_allowed_users(self) -> set[str]:
        return {u.strip().lower() for u in self.LOGIN_ALLOWED_USERS.split(",") if u.strip()}

    @property
    def prowlarr_categories_list(self) -> list[int]:
        return [int(c) for c in self.PROWLARR_CATEGORIES.replace(" ", "").split(",") if c.isdigit()]

    @property
    def usenet_search_configured(self) -> bool:
        return bool(self.PROWLARR_URL and self.PROWLARR_API_KEY)

    @property
    def usenet_send_configured(self) -> bool:
        return bool(self.SABNZBD_URL and self.SABNZBD_API_KEY and self.SABNZBD_CATEGORY)

    @property
    def mam_configured(self) -> bool:
        return bool(self.MAM_ID)

    @property
    def has_abs_credentials(self) -> bool:
        return bool(self.ABS_URL and self.ABS_API_TOKEN and self.ABS_LIBRARY_ID)


@lru_cache(maxsize=1)
def get_settings() -> Settings:
    """Return cached Settings instance."""
    return Settings()


def reload_settings() -> Settings:
    """Clear settings cache and re-read from environment / .env."""
    get_settings.cache_clear()
    return get_settings()
