"""ABS community custom metadata providers (secondary tier).

These implement Audiobookshelf's custom metadata provider contract:
``GET {base}/search?title=<title>&author=<author>`` -> ``{"matches": [ {...}, ... ]}``.
The hosted abs-agg service (provider.vito0912.de) now has authentication enabled: it answers 401
with no Authorization header and 403 to the documented "abs" value (checked 2026-12-19). Its
sources are only used when ABS_COMMUNITY_AUTH holds a token. ABS itself sends ``query`` while
abs-agg documents ``title``, so both are sent.

Hosts are small community services, so every request uses a 5 second timeout and a circuit
breaker that opens after 3 errors in one pass (call :meth:`start_pass` at the top of a pass).
"""

from __future__ import annotations

import time
from dataclasses import dataclass
from typing import Any

import httpx

from backend.providers.base import (
    BaseProvider,
    CircuitBreaker,
    CircuitOpenError,
    HealthResult,
    ProviderError,
    SchemaError,
    require,
)
from backend.providers.editions import apply_edition_type, is_abridged
from backend.providers.models import ProviderBook, SeriesRef

COMMUNITY_TIMEOUT_SECONDS = 5.0
CIRCUIT_THRESHOLD = 3


@dataclass(frozen=True)
class CommunitySource:
    key: str  # graphicaudio, soundbooththeater, podium, audiosilo
    base_url: str
    authorization: str | None = None  # value of the Authorization header
    needs_auth: bool = False  # skipped entirely when no authorization is configured


DEFAULT_SOURCES: tuple[CommunitySource, ...] = (
    CommunitySource("soundbooththeater", "https://provider.vito0912.de/soundbooththeater", needs_auth=True),
    CommunitySource("podium", "https://provider.vito0912.de/podium", needs_auth=True),
    CommunitySource("graphicaudio", "https://provider.vito0912.de/graphicaudio", needs_auth=True),
    CommunitySource("audiosilo", "https://meta.audiosilo.app/abs"),
)


class ABSCommunityProvider(BaseProvider):
    name = "abs_community"
    ALLOWED_HOSTS = ("provider.vito0912.de", "meta.audiosilo.app")
    timeout_seconds = COMMUNITY_TIMEOUT_SECONDS

    def __init__(
        self,
        sources: tuple[CommunitySource, ...] = DEFAULT_SOURCES,
        transport: httpx.AsyncBaseTransport | None = None,
        auth_token: str = "",
        **kwargs: Any,
    ) -> None:
        # One retry at most: the breaker, not retries, protects these hosts.
        kwargs.setdefault("max_retries", 1)
        super().__init__(transport, **kwargs)
        token = (auth_token or "").strip()
        active: list[CommunitySource] = []
        self.skipped: list[str] = []
        for src in sources:
            if src.needs_auth and not (src.authorization or token):
                self.skipped.append(src.key)
                continue
            if src.needs_auth and not src.authorization:
                src = CommunitySource(src.key, src.base_url, token, True)
            active.append(src)
        self.sources = tuple(active)
        self.breakers: dict[str, CircuitBreaker] = {s.key: CircuitBreaker(CIRCUIT_THRESHOLD) for s in sources}

    def start_pass(self) -> None:
        for breaker in self.breakers.values():
            breaker.reset()

    async def search_source(
        self, source: CommunitySource, query: str, author: str | None = None
    ) -> list[ProviderBook]:
        breaker = self.breakers[source.key]
        if breaker.is_open:
            raise CircuitOpenError(self.name, f"circuit open for {source.key}")
        params = {"title": query, "query": query}
        if author:
            params["author"] = author
        headers = {"Authorization": source.authorization} if source.authorization else None
        try:
            payload = await self.get_json(f"{source.base_url}/search", params=params, headers=headers)
            matches = require(self.name, payload, "matches", list)
        except ProviderError:
            breaker.record_failure()
            raise
        return [parse_match(m, source.key) for m in matches if isinstance(m, dict) and m.get("title")]

    async def search(self, query: str, author: str | None = None) -> dict[str, list[ProviderBook]]:
        """Search every source whose circuit is closed. Failing sources map to an empty list."""
        results: dict[str, list[ProviderBook]] = {}
        for source in self.sources:
            try:
                results[source.key] = await self.search_source(source, query, author)
            except ProviderError:
                results[source.key] = []
        return results

    async def health_check(self) -> HealthResult:
        """Healthy when every source answers; degraded when some do; broken when none do."""
        self.retries_performed = 0
        started = time.perf_counter()
        per_source: dict[str, str] = {}
        schema_ok = True
        last_status: int | None = None
        for source in self.sources:
            try:
                await self.search_source(source, "the")
                per_source[source.key] = "ok"
                last_status = 200
            except SchemaError as exc:
                schema_ok = False
                per_source[source.key] = str(exc)
            except ProviderError as exc:
                per_source[source.key] = str(exc)
                last_status = exc.http_status or last_status
        for key in self.skipped:
            per_source[key] = "skipped (ABS_COMMUNITY_AUTH not set)"
        ok = sum(1 for v in per_source.values() if v == "ok")
        failures = {k: v for k, v in per_source.items() if v not in ("ok",) and not v.startswith("skipped")}
        if not self.sources:
            status = "broken"
        elif not failures:
            status = "healthy"
        elif ok == 0:
            status = "broken"
        else:
            status = "degraded"
        message = "; ".join(f"{k}: {v}" for k, v in failures.items()) or None
        self.start_pass()  # a health probe must not leave breakers open for the next catalog pass
        latency = round((time.perf_counter() - started) * 1000, 1)
        return HealthResult(self.name, status, last_status, schema_ok, message, latency, {"sources": per_source})


def parse_match(match: dict[str, Any], source_key: str) -> ProviderBook:
    series: list[SeriesRef] = []
    for entry in match.get("series") or []:
        if isinstance(entry, dict) and entry.get("series"):
            seq = entry.get("sequence")
            series.append(SeriesRef(entry["series"], str(seq).strip() if seq not in (None, "") else None))
    year = match.get("publishedYear")
    title = (match.get("title") or "").strip()
    subtitle = (match.get("subtitle") or "").strip() or None
    book = ProviderBook(
        source_provider="abs_community",
        title=title,
        subtitle=subtitle,
        authors=[a.strip() for a in (match.get("author") or "").split(",") if a.strip()],
        narrators=[n.strip() for n in (match.get("narrator") or "").split(",") if n.strip()],
        series=series,
        asin=match.get("asin") or None,
        isbn=match.get("isbn") or None,
        publisher=match.get("publisher"),
        # Only a year is published; leave release_date empty so a placeholder Jan 1 date never
        # drives upcoming/released classification.
        release_date=None,
        language=match.get("language"),
        is_abridged=is_abridged(None, title, subtitle),
        description=match.get("description"),
        cover_url=match.get("cover"),
        provider_ids={"community_source": source_key, "published_year": int(year) if str(year or "").isdigit() else None},
    )
    return apply_edition_type(book, community_source=source_key)
