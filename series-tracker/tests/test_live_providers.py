"""Live provider suite (PLAN_V3 Session 2). Skipped unless RUN_LIVE_PROVIDER_TESTS=1.

Run on the OCI VM (or anywhere with outbound access) from series-tracker/:
    RUN_LIVE_PROVIDER_TESTS=1 python -m pytest -m live -v
Hardcover and Google tests also need HARDCOVER_API_KEY / GOOGLE_BOOKS_API_KEY in .env.
"""

from __future__ import annotations

import os
import time

import pytest

from backend.config import get_settings
from backend.providers.abs_community import ABSCommunityProvider
from backend.providers.apple_books import AppleBooksProvider
from backend.providers.audible import HEALTH_PROBE_ASIN, AudibleProvider
from backend.providers.audnexus import AudnexusProvider
from backend.providers.base import TokenBucket
from backend.providers.google_books import GoogleBooksProvider
from backend.providers.hardcover import HardcoverProvider

pytestmark = [
    pytest.mark.live,
    pytest.mark.skipif(os.environ.get("RUN_LIVE_PROVIDER_TESTS") != "1", reason="set RUN_LIVE_PROVIDER_TESTS=1"),
]


async def test_audible_connectivity_and_schema() -> None:
    async with AudibleProvider(regions=["us"]) as audible:
        health = await audible.health_check()
        assert health.status == "healthy", health.error_message
        book = await audible.get_product(HEALTH_PROBE_ASIN)
        assert book is not None and book.title and book.authors and book.release_date


async def test_audible_regional_fallback_reaches_uk() -> None:
    # The UK store uses its own ASINs for many titles (Project Hail Mary's US ASIN returns a
    # stub there), so find a UK ASIN by searching the UK store, then look it up with uk only.
    async with AudibleProvider(regions=["uk"]) as audible:
        hits = await audible.search(title="Project Hail Mary", author="Andy Weir", page_size=5)
        assert hits, "UK search returned no titles"
        book = await audible.get_product(hits[0].asin)
        assert book is not None and book.region == "uk"
    async with AudibleProvider(regions=["us", "uk"]) as audible:
        assert await audible.get_product("B000000000") is None  # unknown everywhere


async def test_audible_deal_groups_return_price_and_plans() -> None:
    async with AudibleProvider(regions=["us"]) as audible:
        book = await audible.get_product(HEALTH_PROBE_ASIN, include_deals=True)
        assert book is not None
        assert book.price_list is not None and book.price_currency == "USD"
        assert book.audible_plus in (True, False)


async def test_audible_narrator_search_paginates() -> None:
    async with AudibleProvider(regions=["us"]) as audible:
        results = await audible.search_by_narrator("Ray Porter")
        asins = [b.asin for b in results]
        assert len(asins) > 50, "expected two pages for a prolific narrator"
        assert len(set(asins)) == len(asins)
        dates = [b.release_date for b in results if b.release_date]
        assert dates[:10] == sorted(dates[:10], reverse=True)


async def test_audnexus_book() -> None:
    async with AudnexusProvider(regions=["us"]) as audnexus:
        book = await audnexus.get_book(HEALTH_PROBE_ASIN)
        assert book is not None and book.narrators


@pytest.mark.skipif(not get_settings().HARDCOVER_API_KEY, reason="HARDCOVER_API_KEY not set")
async def test_hardcover_series_and_rate_limit_backoff() -> None:
    bucket = TokenBucket(rate=30, per=60, capacity=2)
    async with HardcoverProvider(get_settings().HARDCOVER_API_KEY, rate_limiter=bucket) as hc:
        assert (await hc.health_check()).status == "healthy"
        started = time.monotonic()
        series = await hc.resolve_series("Cradle", author="Will Wight")
        assert series is not None and len(series.books) >= 10
        # resolve_series made 2 calls on top of the health probe; the third had to wait ~2s.
        assert time.monotonic() - started >= 1.5


async def test_apple_books_search() -> None:
    async with AppleBooksProvider(regions=["us"]) as apple:
        books = await apple.search("Red Rising Pierce Brown")
        assert books and all(b.provider_ids["apple_collection_id"] for b in books)


async def test_abs_community_sources_answer() -> None:
    async with ABSCommunityProvider() as community:
        health = await community.health_check()
        assert health.status in ("healthy", "degraded"), health.error_message


async def test_google_books_cover_lookup() -> None:
    async with GoogleBooksProvider(get_settings().GOOGLE_BOOKS_API_KEY) as google:
        info = await google.lookup("9780593135204")
        assert info is not None and (info.cover_url or info.description)


async def test_audible_series_children_resolve() -> None:
    async with AudibleProvider(regions=["us"]) as audible:
        hits = await audible.search(title="Dungeon Crawler Carl", author="Matt Dinniman", page_size=10)
        series_asin = next(
            (s.provider_series_id for b in hits for s in b.series if s.provider_series_id), None
        )
        assert series_asin, "no series ASIN on search results"
        series = await audible.get_series(series_asin)
        assert series is not None and series.name
        assert len(series.books) >= 5
        seqs = [b.series[0].sequence for b in series.books]
        assert seqs[0] in ("1", "1.0")
