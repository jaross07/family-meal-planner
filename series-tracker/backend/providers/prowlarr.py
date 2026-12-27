"""Prowlarr client for Usenet availability (Phase 2, December 21, 2026).

The tracker searches Justin's Prowlarr on Whatbox rather than each indexer, so indexer keys stay in
one place. Only the enabled Usenet indexers are searched, named by id: the laptop test (December 23,
2026) showed Prowlarr 2.7 answering every search with nothing for ``indexerIds=-2`` ("all Usenet"),
while the same search by NZBgeek's own id found results. The search runs in the audiobook category (Newznab 3030) and Books (7000), where some indexers file
audiobooks, unless PROWLARR_CATEGORIES says otherwise; availability.match_releases keeps a result
filed outside Audio only when its name says it is audio.

Prowlarr's ``downloadUrl`` points back at Prowlarr itself and carries its API key in the query
string. :func:`strip_api_key` removes it before anything is stored, and :meth:`fetch_nzb` puts it
back when the file is fetched, only for URLs on Prowlarr's own host.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

import httpx

from backend.providers.base import BaseProvider, HealthResult, ProviderError, SchemaError, require

AUDIOBOOK_CATEGORY = 3030  # Newznab Audio > Audiobook
MAX_NZB_BYTES = 20 * 1024 * 1024


@dataclass
class Release:
    guid: str
    title: str
    indexer: str | None
    indexer_id: int | None
    size_bytes: int | None
    publish_date: str | None
    grabs: int | None
    info_url: str | None
    download_url: str | None  # without the API key
    protocol: str
    categories: list[int]


def strip_api_key(url: str | None) -> str | None:
    """``url`` without an ``apikey`` query parameter."""
    if not url:
        return url
    parts = urlsplit(url)
    query = [(k, v) for k, v in parse_qsl(parts.query, keep_blank_values=True) if k.lower() != "apikey"]
    return urlunsplit((parts.scheme, parts.netloc, parts.path, urlencode(query), parts.fragment))


def _with_api_key(url: str, key: str) -> str:
    parts = urlsplit(url)
    query = [(k, v) for k, v in parse_qsl(parts.query, keep_blank_values=True) if k.lower() != "apikey"]
    query.append(("apikey", key))
    return urlunsplit((parts.scheme, parts.netloc, parts.path, urlencode(query), parts.fragment))


def _int(value: Any) -> int | None:
    try:
        return int(value) if value is not None else None
    except (TypeError, ValueError):
        return None


class ProwlarrProvider(BaseProvider):
    name = "prowlarr"
    timeout_seconds = 60.0  # Prowlarr waits for every indexer before it answers

    def __init__(self, base_url: str, api_key: str, categories: list[int] | None = None,
                 transport: httpx.AsyncBaseTransport | None = None, **kwargs: Any) -> None:
        kwargs.setdefault("max_retries", 1)  # a retry repeats the search on every indexer
        super().__init__(transport, **kwargs)
        self.base_url = (base_url or "").rstrip("/")
        self.api_key = api_key or ""
        self.categories = categories or [AUDIOBOOK_CATEGORY]
        host = urlsplit(self.base_url).hostname or ""
        self.ALLOWED_HOSTS = (host,) if host else ()
        self._usenet_ids: list[int] | None = None  # looked up once per client (one sweep)

    @property
    def configured(self) -> bool:
        return bool(self.base_url and self.api_key)

    def _headers(self) -> dict[str, str]:
        return {"X-Api-Key": self.api_key}

    async def usenet_indexers(self) -> list[dict[str, Any]]:
        """Prowlarr's enabled Usenet indexers."""
        indexers = await self.get_json(f"{self.base_url}/api/v1/indexer", headers=self._headers())
        if not isinstance(indexers, list):
            raise SchemaError(self.name, "indexer list is not a list")
        return [i for i in indexers if isinstance(i, dict) and i.get("enable")
                and str(i.get("protocol") or "").lower() == "usenet" and isinstance(i.get("id"), int)]

    async def search(self, query: str, limit: int = 100) -> list[Release]:
        """Usenet releases for ``query`` in the audiobook categories."""
        if not self.configured:
            raise ProviderError(self.name, "PROWLARR_URL and PROWLARR_API_KEY must be set")
        if self._usenet_ids is None:
            ids = [i["id"] for i in await self.usenet_indexers()]
            if not ids:
                raise ProviderError(self.name, "no enabled Usenet indexers in Prowlarr", http_status=200)
            self._usenet_ids = ids
        params: list[tuple[str, Any]] = [("query", query), ("type", "search"), ("limit", limit)]
        params += [("indexerIds", i) for i in self._usenet_ids]
        params += [("categories", c) for c in self.categories]
        resp = await self.request("GET", f"{self.base_url}/api/v1/search", params=params, headers=self._headers())
        payload = self.parse_json(resp)
        if not isinstance(payload, list):
            raise SchemaError(self.name, f"search returned {type(payload).__name__}, expected list")
        out: list[Release] = []
        for row in payload:
            if not isinstance(row, dict) or not row.get("title") or not row.get("guid"):
                continue
            protocol = str(row.get("protocol") or "").lower()
            if protocol and protocol != "usenet":
                continue  # Prowlarr was asked for Usenet only; never pass a torrent through
            cats = [c.get("id") for c in row.get("categories") or [] if isinstance(c, dict)]
            out.append(Release(
                guid=str(row["guid"]),
                title=str(row["title"]),
                indexer=row.get("indexer"),
                indexer_id=_int(row.get("indexerId")),
                size_bytes=_int(row.get("size")),
                publish_date=row.get("publishDate"),
                grabs=_int(row.get("grabs")),
                info_url=row.get("infoUrl") or row.get("commentUrl"),
                download_url=strip_api_key(row.get("downloadUrl")),
                protocol=protocol or "usenet",
                categories=[c for c in cats if isinstance(c, int)],
            ))
        return out

    async def fetch_nzb(self, download_url: str) -> bytes:
        """The NZB file behind a stored ``download_url`` (Prowlarr's own host only)."""
        if not self.configured:
            raise ProviderError(self.name, "PROWLARR_URL and PROWLARR_API_KEY must be set")
        # request() also enforces the host allowlist, so a stored URL can't point anywhere else.
        # The key goes in the query only, never in a header: Prowlarr may redirect to the indexer,
        # and httpx would carry a custom header there (a redirect doesn't carry the old query).
        resp = await self.request("GET", _with_api_key(download_url, self.api_key),
                                  headers={"Accept": "application/x-nzb, */*"})
        body = resp.content
        if len(body) > MAX_NZB_BYTES:
            raise ProviderError(self.name, "the NZB file is too large")
        if b"<nzb" not in body[:4096].lower():
            raise ProviderError(self.name, "the indexer did not return an NZB file (it may be over its download limit)")
        return body

    async def health_check(self) -> HealthResult:
        if not self.configured:
            return HealthResult(self.name, "broken", None, True, "PROWLARR_URL and PROWLARR_API_KEY must be set")

        async def probe() -> dict[str, Any]:
            status = await self.get_json(f"{self.base_url}/api/v1/system/status", headers=self._headers())
            require(self.name, status, "version", str)
            usenet = await self.usenet_indexers()
            if not usenet:
                raise ProviderError(self.name, "no enabled Usenet indexers in Prowlarr", http_status=200)
            return {"version": status["version"], "usenet_indexers": len(usenet)}

        return await self._timed_probe(probe)
