"""Audnexus client: normalised Audible metadata for release dates, narrators and series."""

from __future__ import annotations

from typing import Any

import httpx

from backend.providers.base import BaseProvider, HealthResult, TokenBucket, require
from backend.providers.editions import apply_edition_type, is_abridged
from backend.providers.models import ProviderBook, SeriesRef

AUDNEXUS_BASE = "https://api.audnex.us"
HEALTH_PROBE_ASIN = "B08G9PRS1K"

# Audnexus uses Audible's region codes.
SUPPORTED_REGIONS = frozenset({"us", "uk", "ca", "au", "de", "fr", "it", "es", "in", "jp"})


class AudnexusProvider(BaseProvider):
    name = "audnexus"
    ALLOWED_HOSTS = ("api.audnex.us",)

    def __init__(
        self,
        regions: list[str] | tuple[str, ...] = ("us",),
        transport: httpx.AsyncBaseTransport | None = None,
        **kwargs: Any,
    ) -> None:
        # Audnexus is a free community service; stay well under its limits.
        kwargs.setdefault("rate_limiter", TokenBucket(rate=60, per=60))
        super().__init__(transport, **kwargs)
        self.regions = [r for r in (x.lower() for x in regions) if r in SUPPORTED_REGIONS] or ["us"]

    async def get_book(self, asin: str) -> ProviderBook | None:
        for region in self.regions:
            resp = await self.request(
                "GET", f"{AUDNEXUS_BASE}/books/{asin}", params={"region": region}, allow_404=True
            )
            if resp.status_code == 404:
                continue
            payload = self.parse_json(resp)
            validate_book_schema(payload)
            return parse_book(payload, region)
        return None

    async def get_author(self, author_asin: str) -> dict[str, Any] | None:
        for region in self.regions:
            resp = await self.request(
                "GET", f"{AUDNEXUS_BASE}/authors/{author_asin}", params={"region": region}, allow_404=True
            )
            if resp.status_code == 404:
                continue
            payload = self.parse_json(resp)
            require(self.name, payload, "asin", str)
            require(self.name, payload, "name", str)
            return payload
        return None

    async def health_check(self) -> HealthResult:
        async def probe() -> dict[str, Any]:
            payload = await self.get_json(
                f"{AUDNEXUS_BASE}/books/{HEALTH_PROBE_ASIN}", params={"region": self.regions[0]}
            )
            validate_book_schema(payload)
            return {"asin": HEALTH_PROBE_ASIN}

        return await self._timed_probe(probe)


def validate_book_schema(payload: Any) -> None:
    require("audnexus", payload, "asin", str)
    require("audnexus", payload, "title", str)
    require("audnexus", payload, "authors", list)
    require("audnexus", payload, "releaseDate", str)
    if "narrators" in payload:
        require("audnexus", payload, "narrators", list)
    if "seriesPrimary" in payload:
        require("audnexus", payload, "seriesPrimary", dict)


def _series(payload: dict[str, Any]) -> list[SeriesRef]:
    refs: list[SeriesRef] = []
    for key in ("seriesPrimary", "seriesSecondary"):
        entry = payload.get(key)
        if isinstance(entry, dict) and entry.get("name"):
            pos = entry.get("position")
            refs.append(SeriesRef(entry["name"], str(pos).strip() if pos not in (None, "") else None, entry.get("asin")))
    return refs


def parse_book(payload: dict[str, Any], region: str | None = None) -> ProviderBook:
    title = (payload.get("title") or "").strip()
    subtitle = (payload.get("subtitle") or "").strip() or None
    release = payload.get("releaseDate")
    format_type = payload.get("formatType")
    book = ProviderBook(
        source_provider="audible",  # Audnexus mirrors Audible; books.source_provider has no audnexus value
        title=title,
        subtitle=subtitle,
        authors=[a["name"] for a in payload.get("authors") or [] if isinstance(a, dict) and a.get("name")],
        narrators=[n["name"] for n in payload.get("narrators") or [] if isinstance(n, dict) and n.get("name")],
        series=_series(payload),
        asin=payload.get("asin"),
        isbn=payload.get("isbn"),
        publisher=payload.get("publisherName"),
        release_date=release[:10] if isinstance(release, str) and release else None,
        language=payload.get("language"),
        format_type=format_type,
        is_abridged=is_abridged(format_type, title, subtitle),
        description=payload.get("summary") or payload.get("description"),
        cover_url=payload.get("image"),
        provider_ids={"via": "audnexus"},
        region=region,
    )
    return apply_edition_type(book)
