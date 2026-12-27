"""SABnzbd client: hand an NZB to Justin's SABnzbd on Whatbox (Phase 2, December 21, 2026).

The tracker uploads the NZB itself (``mode=addfile``) instead of giving SABnzbd a link, so
SABnzbd never needs to reach Prowlarr and no Prowlarr key leaves the tracker. The book lands in
SABNZBD_CATEGORY (the audiobooks category, which saves to ~/files/audiobookStaging), where the
organizer's 15-minute cron files it into the library.
"""

from __future__ import annotations

import re
from typing import Any
from urllib.parse import urlsplit

import httpx

from backend.providers.base import BaseProvider, HealthResult, ProviderError, SchemaError

_SAFE_NAME = re.compile(r"[^\w .,'()&!-]+")


_ASIN = re.compile(r"^[A-Z0-9]{10}$")


def job_name(text: str, asin: str | None = None) -> str:
    """A tidy SABnzbd job name ("Author - Title [ASIN]"), safe as a folder name.

    SABnzbd names the download folder after the job, and the seedbox's audiobook organizer reads an
    ASIN in square brackets from the folder name ("Dune [B002V1O776]") to look the book up. Without
    it a Usenet download has no Libation JSON or ID.txt and is left in staging."""
    cleaned = re.sub(r"\s+", " ", _SAFE_NAME.sub(" ", text).strip(" .")) or "audiobook"
    tag = f" [{asin.strip().upper()}]" if asin and _ASIN.match(asin.strip().upper()) else ""
    return cleaned[:150 - len(tag)].rstrip(" .") + tag


class NoAnswer(ProviderError):
    """The NZB was uploaded (or partly) but SABnzbd gave no answer: the job may be queued."""


class SABnzbdClient(BaseProvider):
    name = "sabnzbd"

    def __init__(self, base_url: str, api_key: str, category: str,
                 transport: httpx.AsyncBaseTransport | None = None, **kwargs: Any) -> None:
        kwargs.setdefault("max_retries", 0)  # never risk adding the same job twice
        super().__init__(transport, **kwargs)
        self.base_url = (base_url or "").rstrip("/")
        self.api_key = api_key or ""
        self.category = category or ""
        host = urlsplit(self.base_url).hostname or ""
        self.ALLOWED_HOSTS = (host,) if host else ()

    @property
    def configured(self) -> bool:
        return bool(self.base_url and self.api_key and self.category)

    @property
    def api_url(self) -> str:
        return f"{self.base_url}/api"

    def _check(self, payload: Any) -> dict[str, Any]:
        if not isinstance(payload, dict):
            raise SchemaError(self.name, f"answer is {type(payload).__name__}, expected an object")
        if payload.get("status") is False or payload.get("error"):
            # e.g. "API Key Incorrect"; SABnzbd answers these with HTTP 200
            raise ProviderError(self.name, str(payload.get("error") or "SABnzbd refused the request"), http_status=200)
        return payload

    async def _call(self, mode: str, **params: Any) -> dict[str, Any]:
        resp = await self.request("GET", self.api_url,
                                  params={"mode": mode, "output": "json", "apikey": self.api_key, **params})
        return self._check(self.parse_json(resp))

    async def categories(self) -> list[str]:
        payload = await self._call("get_cats")
        cats = payload.get("categories")
        if not isinstance(cats, list):
            raise SchemaError(self.name, "get_cats has no categories list")
        return [str(c) for c in cats]

    async def add_nzb(self, nzb: bytes, name: str, asin: str | None = None) -> str | None:
        """Queue ``nzb`` in the audiobooks category. Returns SABnzbd's job id (nzo_id)."""
        if not self.configured:
            raise ProviderError(self.name, "SABNZBD_URL, SABNZBD_API_KEY and SABNZBD_CATEGORY must be set")
        if not self.ALLOWED_HOSTS:
            raise ProviderError(self.name, "SABNZBD_URL has no host")
        filename = f"{job_name(name, asin)}.nzb"
        # Not BaseProvider.request(): that sends JSON, and this is a multipart upload. No retries.
        try:
            resp = await self.client.post(
                self.api_url,
                params={"mode": "addfile", "output": "json", "apikey": self.api_key,
                        "cat": self.category, "nzbname": job_name(name, asin)},
                files={"name": (filename, nzb, "application/x-nzb")},
            )
        except (httpx.ReadTimeout, httpx.WriteTimeout) as exc:
            raise NoAnswer(self.name, "SABnzbd didn't answer in time") from exc
        except httpx.HTTPError as exc:
            raise ProviderError(self.name, f"couldn't reach SABnzbd: {type(exc).__name__}") from exc
        if resp.status_code >= 400:
            raise ProviderError(self.name, f"HTTP {resp.status_code} from SABnzbd", http_status=resp.status_code)
        payload = self._check(self.parse_json(resp))
        ids = payload.get("nzo_ids")
        if payload.get("status") is not True or not isinstance(ids, list) or not ids:
            raise ProviderError(self.name, "SABnzbd did not accept the NZB", http_status=resp.status_code)
        return str(ids[0])

    async def health_check(self) -> HealthResult:
        if not self.configured:
            return HealthResult(self.name, "broken", None, True,
                                "SABNZBD_URL, SABNZBD_API_KEY and SABNZBD_CATEGORY must be set")

        async def probe() -> dict[str, Any]:
            cats = await self.categories()  # also proves the API key
            if self.category not in cats:
                raise ProviderError(self.name, f"SABnzbd has no category named {self.category!r} "
                                               f"(it has: {', '.join(c for c in cats if c != '*')})", http_status=200)
            return {"category": self.category}

        return await self._timed_probe(probe)
