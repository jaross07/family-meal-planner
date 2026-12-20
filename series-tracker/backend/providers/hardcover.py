"""Hardcover GraphQL client (secondary tier), rate limited to 30 requests per minute."""

from __future__ import annotations

from typing import Any

import httpx

from backend.normalize import normalize_text
from backend.providers.base import (
    BaseProvider,
    HealthResult,
    ProviderError,
    SchemaError,
    TokenBucket,
    require,
)
from backend.providers.editions import apply_edition_type
from backend.providers.models import ProviderBook, ProviderSeries, SeriesRef

HARDCOVER_GRAPHQL_URL = "https://api.hardcover.app/v1/graphql"
HARDCOVER_RATE_PER_MINUTE = 30  # Hardcover allows 60/min with a burst of 10; the plan caps us at 30
AUDIOBOOK_READING_FORMAT_ID = 2  # reading_format_id: 1 read, 2 listened (audio), 4 ebook

_BOOK_FIELDS = """
  id
  title
  subtitle
  release_date
  description
  contributions { author { id name } contribution }
  editions(where: {reading_format_id: {_eq: %d}}, order_by: {release_date: desc}, limit: 3) {
    id
    asin
    isbn_13
    release_date
    edition_format
    publisher { name }
    language { code2 }
  }
""" % AUDIOBOOK_READING_FORMAT_ID

SERIES_BY_ID_QUERY = (
    """
query SeriesById($id: Int!) {
  series(where: {id: {_eq: $id}}) {
    id
    name
    author { name }
    book_series(order_by: {position: asc}) {
      position
      book { %s }
    }
  }
}
"""
    % _BOOK_FIELDS
)

BOOK_BY_SLUG_QUERY = (
    """
query BookBySlug($slug: String!) {
  books(where: {slug: {_eq: $slug}}, limit: 1) { %s }
}
"""
    % _BOOK_FIELDS
)

# Hardcover disables _like/_ilike/_regex (403), so name lookup goes through the Typesense-backed
# `search` query. `results` is raw Typesense JSON: {"hits": [{"document": {...}}], ...}.
SERIES_SEARCH_QUERY = """
query SeriesByName($name: String!) {
  search(query: $name, query_type: "Series", per_page: 10, page: 1) {
    ids
    results
  }
}
"""

HEALTH_QUERY = "query Health { me { id } }"


class HardcoverProvider(BaseProvider):
    name = "hardcover"
    ALLOWED_HOSTS = ("api.hardcover.app",)

    def __init__(
        self,
        api_key: str,
        transport: httpx.AsyncBaseTransport | None = None,
        **kwargs: Any,
    ) -> None:
        kwargs.setdefault("rate_limiter", TokenBucket(rate=HARDCOVER_RATE_PER_MINUTE, per=60, capacity=5))
        super().__init__(transport, **kwargs)
        key = (api_key or "").strip()
        # Hardcover's settings page shows the token with a "Bearer " prefix; accept both forms.
        self.authorization = key if key.lower().startswith("bearer ") else (f"Bearer {key}" if key else "")

    async def query(self, query: str, variables: dict[str, Any] | None = None) -> dict[str, Any]:
        if not self.authorization:
            raise ProviderError(self.name, "HARDCOVER_API_KEY is not configured", http_status=401)
        resp = await self.request(
            "POST",
            HARDCOVER_GRAPHQL_URL,
            json={"query": query, "variables": variables or {}},
            headers={"authorization": self.authorization, "content-type": "application/json"},
        )
        payload = self.parse_json(resp)
        if isinstance(payload, dict) and payload.get("errors"):
            messages = "; ".join(
                str(e.get("message", e)) if isinstance(e, dict) else str(e) for e in payload["errors"]
            )
            lowered = messages.lower()
            # Hasura reports field/type drift as validation errors -> schema problem.
            if "not found in type" in lowered or "validation" in lowered:
                raise SchemaError(self.name, f"GraphQL schema error: {messages}", http_status=resp.status_code)
            if "jwt" in lowered or "unauthorized" in lowered or "authoriz" in lowered:
                raise ProviderError(self.name, f"auth error: {messages}", http_status=401)
            raise ProviderError(self.name, f"GraphQL error: {messages}", http_status=resp.status_code)
        return require(self.name, payload, "data", dict)

    async def search_series(self, name: str, author: str | None = None) -> list[dict[str, Any]]:
        """Find series by name via ``search``; rows look like ``{"id", "name", "author": {"name"}}``.

        Rows whose author matches come first.
        """
        data = await self.query(SERIES_SEARCH_QUERY, {"name": name.strip()})
        search = require(self.name, data, "search", dict)
        rows = parse_series_search(search)
        if author:
            wanted = normalize_text(author)
            rows.sort(
                key=lambda r: 0
                if normalize_text(((r.get("author") or {}).get("name"))) == wanted
                else 1
            )
        return rows

    async def get_book_by_slug(self, slug: str) -> ProviderBook | None:
        """A hardcover.app/books/<slug> page as a ProviderBook (ASIN from its newest audio edition)."""
        data = await self.query(BOOK_BY_SLUG_QUERY, {"slug": slug})
        rows = require(self.name, data, "books", list)
        if not rows or not isinstance(rows[0], dict):
            return None
        book = parse_book(rows[0])
        # Every audio edition's ASIN, oldest first: a link means the book, and the original release
        # is a better pick than the newest re-release.
        editions = [e for e in rows[0].get("editions") or [] if isinstance(e, dict) and e.get("asin")]
        editions.sort(key=lambda e: e.get("release_date") or "9999")
        book.provider_ids["audio_asins"] = [e["asin"] for e in editions]
        return book

    async def get_series(self, series_id: int) -> ProviderSeries | None:
        data = await self.query(SERIES_BY_ID_QUERY, {"id": int(series_id)})
        rows = require(self.name, data, "series", list)
        if not rows:
            return None
        row = rows[0]
        validate_series_schema(row)
        series = ProviderSeries(
            source_provider="hardcover",
            name=row["name"],
            provider_series_id=str(row["id"]),
            author=(row.get("author") or {}).get("name"),
        )
        for entry in row["book_series"]:
            book = entry.get("book")
            if not isinstance(book, dict):
                continue
            pos = entry.get("position")
            ref = SeriesRef(series.name, _fmt_position(pos), str(row["id"]))
            series.books.append(parse_book(book, ref))
        return series

    async def resolve_series(
        self, name: str, author: str | None = None, series_id: int | None = None
    ) -> ProviderSeries | None:
        """PLAN_V3 Step B.4: stored id first, else ``_ilike`` name with author matching."""
        if series_id:
            found = await self.get_series(series_id)
            if found is not None:
                return found
        candidates = await self.search_series(name, author)
        if not candidates:
            return None
        if author:
            wanted = normalize_text(author)
            matching = [c for c in candidates if normalize_text((c.get("author") or {}).get("name")) == wanted]
            if not matching:
                return None
            candidates = matching
        return await self.get_series(int(candidates[0]["id"]))

    async def health_check(self) -> HealthResult:
        async def probe() -> dict[str, Any]:
            data = await self.query(HEALTH_QUERY)
            me = data.get("me")
            if not isinstance(me, list):
                raise SchemaError(self.name, "field 'me' is not a list")
            return {"authenticated": bool(me)}

        return await self._timed_probe(probe)


def parse_series_search(search: dict[str, Any]) -> list[dict[str, Any]]:
    results = search.get("results")
    if not isinstance(results, dict) or not isinstance(results.get("hits"), list):
        raise SchemaError("hardcover", "search.results.hits missing")
    ids = search.get("ids") if isinstance(search.get("ids"), list) else []
    rows: list[dict[str, Any]] = []
    for idx, hit in enumerate(results["hits"]):
        doc = hit.get("document") if isinstance(hit, dict) else None
        if not isinstance(doc, dict) or not doc.get("name"):
            continue
        raw_id = doc.get("id", ids[idx] if idx < len(ids) else None)
        try:
            series_id = int(raw_id)
        except (TypeError, ValueError):
            continue
        author_name = doc.get("author_name")
        if not author_name and isinstance(doc.get("author"), dict):
            author_name = doc["author"].get("name")
        rows.append(
            {
                "id": series_id,
                "name": doc["name"],
                "books_count": doc.get("books_count"),
                "primary_books_count": doc.get("primary_books_count"),
                "author": {"name": author_name},
            }
        )
    return rows


def validate_series_schema(row: Any) -> None:
    require("hardcover", row, "id", int)
    require("hardcover", row, "name", str)
    require("hardcover", row, "book_series", list)


def _fmt_position(pos: Any) -> str | None:
    if pos is None:
        return None
    if isinstance(pos, float) and pos.is_integer():
        return str(int(pos))
    return str(pos)


def parse_book(book: dict[str, Any], series_ref: SeriesRef | None = None) -> ProviderBook:
    editions = [e for e in book.get("editions") or [] if isinstance(e, dict)]
    edition = editions[0] if editions else {}
    authors = [
        c["author"]["name"]
        for c in book.get("contributions") or []
        if isinstance(c, dict)
        and isinstance(c.get("author"), dict)
        and c["author"].get("name")
        and (c.get("contribution") in (None, "", "Author"))
    ]
    narrators = [
        c["author"]["name"]
        for c in book.get("contributions") or []
        if isinstance(c, dict)
        and isinstance(c.get("author"), dict)
        and c["author"].get("name")
        and (c.get("contribution") or "").lower() == "narrator"
    ]
    result = ProviderBook(
        source_provider="hardcover",
        title=(book.get("title") or "").strip(),
        subtitle=(book.get("subtitle") or "").strip() or None,
        authors=authors,
        narrators=narrators,
        series=[series_ref] if series_ref else [],
        asin=edition.get("asin") or None,
        isbn=edition.get("isbn_13") or None,
        publisher=(edition.get("publisher") or {}).get("name") if isinstance(edition.get("publisher"), dict) else None,
        release_date=edition.get("release_date") or book.get("release_date"),
        language=(edition.get("language") or {}).get("code2") if isinstance(edition.get("language"), dict) else None,
        format_type=edition.get("edition_format"),
        description=book.get("description"),
        provider_ids={
            "hardcover_book_id": book.get("id"),
            "hardcover_edition_id": edition.get("id"),
            "has_audio_edition": bool(editions),
        },
    )
    return apply_edition_type(result)
