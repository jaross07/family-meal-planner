"""Apple Books / iTunes Search API client (secondary tier), grouped by collectionId."""

from __future__ import annotations

import re
from typing import Any

import httpx

from backend.providers.base import BaseProvider, HealthResult, TokenBucket, require
from backend.providers.editions import apply_edition_type, is_abridged
from backend.providers.models import ProviderBook, SeriesRef

ITUNES_SEARCH_URL = "https://itunes.apple.com/search"
ITUNES_LOOKUP_URL = "https://itunes.apple.com/lookup"
APPLE_RATE_PER_MINUTE = 20  # Apple documents "approximately 20 calls per minute"
MAX_LIMIT = 200

# iTunes puts series info in the title: "Title: Series Name, Book 2" or "Title (Series Name, Book 2)".
_SERIES_IN_TITLE_RE = re.compile(
    r"^(?P<title>.+?)\s*(?:[:(\[]\s*)(?P<series>[^:()\[\]]+?),?\s+(?:Book|Volume|Vol\.?|#)\s*(?P<seq>\d+(?:\.\d+)?)\s*[)\]]?\s*$",
    re.IGNORECASE,
)
# Apple country storefront per Audible region code.
REGION_TO_COUNTRY = {"us": "us", "uk": "gb", "ca": "ca", "au": "au", "de": "de", "fr": "fr", "it": "it", "es": "es", "in": "in", "jp": "jp"}


class AppleBooksProvider(BaseProvider):
    name = "apple_books"
    ALLOWED_HOSTS = ("itunes.apple.com",)

    def __init__(
        self,
        regions: list[str] | tuple[str, ...] = ("us",),
        transport: httpx.AsyncBaseTransport | None = None,
        **kwargs: Any,
    ) -> None:
        kwargs.setdefault("rate_limiter", TokenBucket(rate=APPLE_RATE_PER_MINUTE, per=60, capacity=5))
        super().__init__(transport, **kwargs)
        self.country = REGION_TO_COUNTRY.get((list(regions) or ["us"])[0].lower(), "us")

    async def search(self, term: str, limit: int = 50) -> list[ProviderBook]:
        payload = await self.get_json(
            ITUNES_SEARCH_URL,
            params={
                "term": term,
                "media": "audiobook",
                "entity": "audiobook",
                "country": self.country,
                "limit": min(limit, MAX_LIMIT),
            },
        )
        return parse_results(payload)

    async def search_author(self, author: str, limit: int = 200) -> list[ProviderBook]:
        payload = await self.get_json(
            ITUNES_SEARCH_URL,
            params={
                "term": author,
                "media": "audiobook",
                "entity": "audiobook",
                "attribute": "authorTerm",
                "country": self.country,
                "limit": min(limit, MAX_LIMIT),
            },
        )
        return parse_results(payload)

    async def lookup(self, collection_id: str | int) -> ProviderBook | None:
        payload = await self.get_json(
            ITUNES_LOOKUP_URL, params={"id": str(collection_id), "country": self.country}
        )
        books = parse_results(payload)
        return books[0] if books else None

    async def health_check(self) -> HealthResult:
        async def probe() -> dict[str, Any]:
            payload = await self.get_json(
                ITUNES_SEARCH_URL,
                params={"term": "project hail mary", "media": "audiobook", "entity": "audiobook", "country": self.country, "limit": 1},
            )
            validate_results_schema(payload)
            return {"result_count": payload.get("resultCount")}

        return await self._timed_probe(probe)


def validate_results_schema(payload: Any) -> None:
    require("apple_books", payload, "resultCount", int)
    results = require("apple_books", payload, "results", list)
    for idx, item in enumerate(results[:5]):
        require("apple_books", payload, f"results[{idx}].collectionId", int)
        require("apple_books", payload, f"results[{idx}].collectionName", str)


def split_series(collection_name: str) -> tuple[str, SeriesRef | None]:
    match = _SERIES_IN_TITLE_RE.match(collection_name.strip())
    if not match:
        return collection_name.strip(), None
    return match.group("title").strip(), SeriesRef(match.group("series").strip(), match.group("seq"))


def parse_results(payload: Any) -> list[ProviderBook]:
    """Parse search/lookup results, keeping one book per collectionId."""
    validate_results_schema(payload)
    books: dict[int, ProviderBook] = {}
    for item in payload["results"]:
        if not isinstance(item, dict) or item.get("wrapperType") not in (None, "audiobook"):
            continue
        cid = item.get("collectionId")
        if not isinstance(cid, int) or cid in books:
            continue
        name = item.get("collectionName") or ""
        title, series = split_series(name)
        release = item.get("releaseDate")
        book = ProviderBook(
            source_provider="apple_books",
            title=title,
            authors=[a.strip() for a in re.split(r"\s*(?:&|,| and )\s*", item.get("artistName") or "") if a.strip()],
            series=[SeriesRef(series.name, series.sequence, None)] if series else [],
            release_date=release[:10] if isinstance(release, str) and release else None,
            description=item.get("description"),
            cover_url=(item.get("artworkUrl100") or "").replace("100x100", "600x600") or None,
            is_abridged=is_abridged(None, name),
            provider_ids={"apple_collection_id": str(cid), "apple_artist_id": item.get("artistId")},
        )
        books[cid] = apply_edition_type(book)
    return list(books.values())
