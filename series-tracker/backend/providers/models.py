"""Provider-neutral records returned by every client, consumed by the Session 3 matcher."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any


@dataclass
class SeriesRef:
    """A book's membership in a series, as reported upstream."""

    name: str
    sequence: str | None = None
    provider_series_id: str | None = None  # Audible series ASIN, Hardcover id, Apple collectionId...


@dataclass
class ProviderBook:
    """One upstream title. ``source_provider`` uses the ``books.source_provider`` vocabulary."""

    source_provider: str
    title: str
    authors: list[str] = field(default_factory=list)
    narrators: list[str] = field(default_factory=list)
    series: list[SeriesRef] = field(default_factory=list)
    subtitle: str | None = None
    asin: str | None = None
    isbn: str | None = None
    publisher: str | None = None
    release_date: str | None = None  # ISO YYYY-MM-DD
    language: str | None = None  # lower-case English name or ISO code, as the provider reports it
    format_type: str | None = None  # e.g. "unabridged", "abridged", "Dramatized Adaptation"
    is_abridged: bool | None = None
    description: str | None = None
    cover_url: str | None = None
    edition_type: str = "standard"  # standard | dramatized (set by editions.detect_edition_type)
    provider_ids: dict[str, Any] = field(default_factory=dict)
    region: str | None = None
    sale_countries: list[str] | None = None  # country codes; None when the provider doesn't say
    # ASINs of the same book's listings in other regions (its UK title), set by the catalog sync.
    regional_asins: list[str] = field(default_factory=list)
    runtime_minutes: int | None = None  # the audiobook's length (Audible runtime_length_min)
    # Deal awareness (Audible only; NULL/None when unknown)
    audible_plus: bool | None = None
    price_list: float | None = None
    price_sale: float | None = None
    price_currency: str | None = None

    @property
    def primary_series(self) -> SeriesRef | None:
        return self.series[0] if self.series else None


@dataclass
class ProviderSeries:
    """A series (or Apple collection) with its ordered children."""

    source_provider: str
    name: str
    provider_series_id: str | None = None
    books: list[ProviderBook] = field(default_factory=list)
    author: str | None = None
