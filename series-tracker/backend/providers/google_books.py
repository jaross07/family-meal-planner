"""Google Books with Open Library fallback (tertiary tier).

Used only for ISBN-keyed cover and description lookups, never for bibliography discovery
(the Bindery lesson in PLAN_V3 Section 2). Health is reported under ``google_books``.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

import httpx

from backend.providers.base import BaseProvider, HealthResult, ProviderError, SchemaError, require

GOOGLE_VOLUMES_URL = "https://www.googleapis.com/books/v1/volumes"
OPEN_LIBRARY_ISBN_URL = "https://openlibrary.org/isbn/{isbn}.json"
OPEN_LIBRARY_COVER_URL = "https://covers.openlibrary.org/b/isbn/{isbn}-L.jpg?default=false"
HEALTH_PROBE_ISBN = "9780593135204"  # Project Hail Mary, hardcover


@dataclass
class CoverInfo:
    isbn: str
    cover_url: str | None = None
    description: str | None = None
    source: str | None = None  # google_books | open_library


def clean_isbn(isbn: str) -> str:
    return "".join(ch for ch in isbn if ch.isdigit() or ch in "Xx").upper()


class GoogleBooksProvider(BaseProvider):
    name = "google_books"
    ALLOWED_HOSTS = ("www.googleapis.com", "openlibrary.org", "covers.openlibrary.org")

    def __init__(
        self,
        api_key: str = "",
        transport: httpx.AsyncBaseTransport | None = None,
        **kwargs: Any,
    ) -> None:
        super().__init__(transport, **kwargs)
        self.api_key = (api_key or "").strip()

    def _key_header(self) -> dict[str, str] | None:
        # Header, not ?key=: httpx logs full request URLs at INFO, which would leak the key.
        return {"x-goog-api-key": self.api_key} if self.api_key else None

    async def _google(self, isbn: str) -> CoverInfo | None:
        payload = await self.get_json(
            GOOGLE_VOLUMES_URL, params={"q": f"isbn:{isbn}", "maxResults": 1}, headers=self._key_header()
        )
        validate_volumes_schema(payload)
        items = payload.get("items") or []
        if not items:
            return None
        info = items[0].get("volumeInfo") or {}
        links = info.get("imageLinks") or {}
        cover = links.get("extraLarge") or links.get("large") or links.get("medium") or links.get("thumbnail")
        if cover:
            cover = cover.replace("http://", "https://", 1)
        if not cover and not info.get("description"):
            return None
        return CoverInfo(isbn, cover, info.get("description"), "google_books")

    async def _open_library(self, isbn: str) -> CoverInfo | None:
        resp = await self.request("GET", OPEN_LIBRARY_ISBN_URL.format(isbn=isbn), allow_404=True)
        if resp.status_code == 404:
            return None
        data = self.parse_json(resp)
        description = data.get("description")
        if isinstance(description, dict):
            description = description.get("value")
        covers = data.get("covers") or []
        cover = OPEN_LIBRARY_COVER_URL.format(isbn=isbn) if covers else None
        if not cover and not description:
            return None
        return CoverInfo(isbn, cover, description if isinstance(description, str) else None, "open_library")

    async def lookup(self, isbn: str) -> CoverInfo | None:
        """Cover + description for an ISBN: Google first, Open Library to fill gaps."""
        isbn = clean_isbn(isbn)
        if not isbn:
            return None
        google: CoverInfo | None = None
        try:
            google = await self._google(isbn)
        except (ProviderError, SchemaError):
            google = None
        if google and google.cover_url and google.description:
            return google
        try:
            ol = await self._open_library(isbn)
        except ProviderError:
            ol = None
        if google is None:
            return ol
        if ol is not None:
            google.cover_url = google.cover_url or ol.cover_url
            google.description = google.description or ol.description
        return google

    async def health_check(self) -> HealthResult:
        async def probe() -> dict[str, Any]:
            payload = await self.get_json(
                GOOGLE_VOLUMES_URL,
                params={"q": f"isbn:{HEALTH_PROBE_ISBN}", "maxResults": 1},
                headers=self._key_header(),
            )
            validate_volumes_schema(payload)
            return {"total_items": payload.get("totalItems"), "keyed": bool(self.api_key)}

        return await self._timed_probe(probe)


def validate_volumes_schema(payload: Any) -> None:
    require("google_books", payload, "totalItems", int)
    if payload.get("items") is not None:
        require("google_books", payload, "items", list)
        if payload["items"]:
            require("google_books", payload, "items[0].volumeInfo", dict)
