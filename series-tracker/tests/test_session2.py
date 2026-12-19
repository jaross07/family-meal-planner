"""Offline tests for Session 2: provider clients, edition detection and health probes."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import httpx
import pytest

from backend.config import Settings
from backend.db import open_db
from backend.health import record_provider_health, run_health_checks
from backend.providers.abs_community import ABSCommunityProvider, CommunitySource
from backend.providers.apple_books import AppleBooksProvider, split_series
from backend.providers.audible import (
    BATCH_RESPONSE_GROUPS,
    AudibleProvider,
    parse_plus,
    parse_price,
)
from backend.providers.audnexus import AudnexusProvider
from backend.providers.base import (
    BaseProvider,
    CircuitOpenError,
    HealthResult,
    ProviderError,
    SchemaError,
    TokenBucket,
    require,
)
from backend.providers.editions import detect_edition_type, is_abridged, passes_guardrails
from backend.providers.google_books import GoogleBooksProvider
from backend.providers.hardcover import HardcoverProvider
from backend.providers.models import ProviderBook


async def _no_sleep(_: float) -> None:
    return None


def _json(data: Any, status: int = 200, headers: dict[str, str] | None = None) -> httpx.Response:
    return httpx.Response(status, json=data, headers=headers)


def audible_product(asin: str, title: str, **extra: Any) -> dict[str, Any]:
    product = {
        "asin": asin,
        "title": title,
        "authors": [{"asin": "B001AUTH", "name": "Andy Weir"}],
        "narrators": [{"name": "Ray Porter"}],
        "publisher_name": "Audible Studios",
        "release_date": "2021-05-04",
        "language": "english",
        "format_type": "unabridged",
        "product_images": {"500": "https://m.media-amazon.com/500.jpg"},
    }
    product.update(extra)
    return product


# -- base plumbing ------------------------------------------------------------------------------


async def test_token_bucket_waits_when_empty() -> None:
    now = [0.0]
    slept: list[float] = []

    async def fake_sleep(seconds: float) -> None:
        slept.append(seconds)
        now[0] += seconds

    bucket = TokenBucket(rate=30, per=60, capacity=2, clock=lambda: now[0], sleep=fake_sleep)
    assert await bucket.acquire() == 0
    assert await bucket.acquire() == 0
    waited = await bucket.acquire()
    assert waited == pytest.approx(2.0)  # 30/min -> one token every 2s
    assert slept == [pytest.approx(2.0)]


async def test_retry_honours_retry_after_then_succeeds() -> None:
    calls = {"n": 0}
    delays: list[float] = []

    async def record_sleep(seconds: float) -> None:
        delays.append(seconds)

    def handler(request: httpx.Request) -> httpx.Response:
        calls["n"] += 1
        if calls["n"] == 1:
            return _json({}, 429, {"Retry-After": "7"})
        if calls["n"] == 2:
            return _json({}, 503)
        return _json({"product": audible_product("B1", "Ok")})

    audible = AudibleProvider(transport=httpx.MockTransport(handler), sleep=record_sleep, rate_limiter=None)
    book = await audible.get_product("B1")
    await audible.aclose()
    assert book is not None and book.title == "Ok"
    assert delays == [7.0, 2.0]  # Retry-After, then base * 2**1


async def test_retries_exhausted_raise_provider_error_and_health_is_degraded() -> None:
    audible = AudibleProvider(
        transport=httpx.MockTransport(lambda r: _json({}, 503)), sleep=_no_sleep, rate_limiter=None
    )
    with pytest.raises(ProviderError) as info:
        await audible.get_product("B1")
    assert info.value.http_status == 503
    health = await audible.health_check()
    await audible.aclose()
    assert health.status == "degraded"
    assert health.http_status == 503


async def test_disallowed_host_is_rejected() -> None:
    class Rogue(BaseProvider):
        name = "rogue"
        ALLOWED_HOSTS = ("api.audible.com",)

    rogue = Rogue(transport=httpx.MockTransport(lambda r: _json({})))
    with pytest.raises(ProviderError, match="allowlist"):
        await rogue.get_json("https://evil.example.com/x")
    await rogue.aclose()


async def test_health_probe_recovered_by_retry_is_healthy(tmp_path: Path) -> None:
    calls = {"n": 0}

    def handler(request: httpx.Request) -> httpx.Response:
        calls["n"] += 1
        if calls["n"] == 1:
            return _json({}, 429)
        return _json({"product": audible_product("B08G9PRS1K", "Project Hail Mary")})

    audible = AudibleProvider(transport=httpx.MockTransport(handler), sleep=_no_sleep, rate_limiter=None)
    result = await audible.health_check()
    await audible.aclose()
    assert result.status == "healthy"
    assert result.details["retries"] == 1
    assert "succeeded after 1 retries" in (result.error_message or "")

    cfg = _settings(tmp_path)
    async with open_db(cfg.db_path) as conn:
        from backend.db import run_migrations

        await run_migrations(conn)
        assert await record_provider_health(conn, result) is False  # no alert queued
        await conn.commit()


def test_require_reports_path() -> None:
    assert require("p", {"a": [{"b": 1}]}, "a[0].b", int) == 1
    with pytest.raises(SchemaError, match="missing field 'a.c'"):
        require("p", {"a": {}}, "a.c", int)
    with pytest.raises(SchemaError, match="expected str"):
        require("p", {"a": 1}, "a", str)


# -- Audible ------------------------------------------------------------------------------------


async def test_audible_regional_fallback_and_parsing() -> None:
    seen_hosts: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen_hosts.append(request.url.host)
        if request.url.host == "api.audible.com":
            return _json({"product": {"asin": "B0UK"}})  # stub = not sold in US
        return _json(
            {
                "product": audible_product(
                    "B0UK",
                    "The Way of Kings",
                    publisher_name="GraphicAudio",
                    format_type="Dramatized Adaptation",
                    relationships=[
                        {"asin": "SER1", "relationship_to_product": "parent", "relationship_type": "series",
                         "sequence": "1", "title": "The Stormlight Archive"},
                        {"asin": "X", "relationship_to_product": "child", "relationship_type": "component"},
                    ],
                )
            }
        )

    audible = AudibleProvider(regions=["us", "uk"], transport=httpx.MockTransport(handler), rate_limiter=None)
    book = await audible.get_product("B0UK")
    await audible.aclose()
    assert seen_hosts == ["api.audible.com", "api.audible.co.uk"]
    assert book is not None
    assert book.region == "uk"
    assert book.edition_type == "dramatized"
    assert book.series[0].name == "The Stormlight Archive"
    assert book.series[0].sequence == "1"
    assert book.narrators == ["Ray Porter"]
    assert book.cover_url.endswith("500.jpg")
    assert book.audible_plus is None  # plans not requested


async def test_audible_404_falls_through_and_none_when_unknown() -> None:
    audible = AudibleProvider(
        regions=["us", "uk"], transport=httpx.MockTransport(lambda r: _json({}, 404)), rate_limiter=None
    )
    assert await audible.get_product("NOPE") is None
    await audible.aclose()


async def test_audible_batch_uses_batch_groups_and_regional_fallback() -> None:
    requests: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        asins = request.url.params["asins"].split(",")
        if request.url.host == "api.audible.com":
            return _json({"products": [audible_product("A1", "One"), {"asin": "A2"}]})
        return _json({"products": [audible_product(a, f"UK {a}") for a in asins]})

    audible = AudibleProvider(regions=["us", "uk"], transport=httpx.MockTransport(handler), rate_limiter=None)
    found = await audible.get_products(["A1", "A2", "A1"])
    await audible.aclose()
    assert set(found) == {"A1", "A2"}
    assert found["A2"].region == "uk"
    groups = requests[0].url.params["response_groups"].split(",")
    assert "series" not in groups and groups == list(BATCH_RESPONSE_GROUPS)
    assert requests[1].url.params["asins"] == "A2"


async def test_audible_series_children_sorted_with_sequence() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/products/SER1"):
            assert "product_desc" in request.url.params["response_groups"].split(",")  # carries title
            return _json(
                {
                    "product": {
                        "asin": "SER1",
                        "title": "Dungeon Crawler Carl",
                        "relationships": [
                            {"asin": "B3", "relationship_to_product": "child", "relationship_type": "series", "sequence": "3", "sort": "3"},
                            {"asin": "B1", "relationship_to_product": "child", "relationship_type": "series", "sequence": "1", "sort": "1"},
                            {"asin": "B15", "relationship_to_product": "child", "relationship_type": "series", "sequence": "1.5", "sort": "1.5"},
                        ],
                    }
                }
            )
        asins = request.url.params["asins"].split(",")
        return _json({"products": [audible_product(a, f"Book {a}") for a in asins]})

    audible = AudibleProvider(transport=httpx.MockTransport(handler), rate_limiter=None)
    series = await audible.get_series("SER1")
    await audible.aclose()
    assert series is not None
    assert [b.asin for b in series.books] == ["B1", "B15", "B3"]
    assert series.books[1].series[0].sequence == "1.5"
    assert series.books[1].series[0].provider_series_id == "SER1"


async def test_audible_narrator_search_paginates_two_pages_newest_first() -> None:
    pages: list[int] = []

    def handler(request: httpx.Request) -> httpx.Response:
        page = int(request.url.params["page"])
        pages.append(page)
        assert request.url.params["narrator"] == "Jeff Hays"
        assert request.url.params["products_sort_by"] == "-ReleaseDate"
        assert "relationships" not in request.url.params["response_groups"]
        products = [audible_product(f"P{page}-{i}", f"T{page}-{i}") for i in range(50)]
        return _json({"products": products, "total_results": 400})

    audible = AudibleProvider(transport=httpx.MockTransport(handler), rate_limiter=None)
    results = await audible.search_by_narrator("Jeff Hays")
    await audible.aclose()
    assert pages == [0, 1]  # Audible pages are 0-based; capped at 2 pages even though 400 exist
    assert len(results) == 100


async def test_audible_search_stops_on_short_page() -> None:
    pages: list[int] = []

    def handler(request: httpx.Request) -> httpx.Response:
        pages.append(int(request.url.params["page"]))
        return _json({"products": [audible_product("Z", "Only")], "total_results": 1})

    audible = AudibleProvider(transport=httpx.MockTransport(handler), rate_limiter=None)
    assert len(await audible.search(author="Someone", max_pages=5)) == 1
    await audible.aclose()
    assert pages == [0]


async def test_audible_deals_lookup_requests_price_and_plan_groups() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        groups = request.url.params["response_groups"].split(",")
        assert "price" in groups and "product_plans" in groups
        return _json(
            {
                "product": audible_product(
                    "D1",
                    "Deal",
                    price={"list_price": {"base": 24.99, "currency_code": "USD"},
                           "lowest_price": {"base": 7.49, "currency_code": "USD", "type": "sale"}},
                    plans=[{"plan_name": "US Minerva"}, {"plan_name": "Radio"}],
                )
            }
        )

    audible = AudibleProvider(transport=httpx.MockTransport(handler), rate_limiter=None)
    deals = await audible.get_products(["D1"], include_deals=True)
    await audible.aclose()
    book = deals["D1"]
    assert (book.price_list, book.price_sale, book.price_currency) == (24.99, 7.49, "USD")
    assert book.audible_plus is True


def test_parse_price_and_plus_edge_cases() -> None:
    member_only = {"price": {"list_price": {"base": 20.0, "currency_code": "GBP"},
                             "lowest_price": {"base": 14.0, "type": "member"}}}
    assert parse_price(member_only) == (20.0, None, "GBP")
    assert parse_price({}) == (None, None, None)
    # Live shape from 2026-12-19: float32 noise, lowest_price type "list" when not on sale.
    live = {"price": {"credit_price": 1.0,
                      "list_price": {"base": 25.219999313354492, "currency_code": "USD", "type": "list"},
                      "lowest_price": {"base": 25.219999313354492, "currency_code": "USD", "type": "list"}}}
    assert parse_price(live) == (25.22, None, "USD")
    assert parse_plus({"plans": [{"plan_name": "AccessViaMusic"}]}) is False
    assert parse_plus({"plans": [{"plan_name": "Radio"}]}) is False
    assert parse_plus({"plans": [{"plan_name": "AYCE Romance"}]}) is True
    assert parse_plus({}) is None
    assert parse_plus({"is_ayce": True}) is True


async def test_audible_health_schema_drift_is_broken() -> None:
    audible = AudibleProvider(
        transport=httpx.MockTransport(lambda r: _json({"product": {"asin": "B08G9PRS1K", "name": "renamed"}})),
        rate_limiter=None,
    )
    result = await audible.health_check()
    await audible.aclose()
    assert result.status == "broken"
    assert result.schema_valid is False
    assert "product.title" in (result.error_message or "")


# -- Audnexus -----------------------------------------------------------------------------------


async def test_audnexus_book_parsing_and_region_fallback() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.params["region"] == "us":
            return _json({"statusCode": 404}, 404)
        return _json(
            {
                "asin": "B0X",
                "title": "Mother of Learning",
                "authors": [{"asin": "A1", "name": "Domagoj Kurmaic"}],
                "narrators": [{"name": "Jack Voraces"}],
                "releaseDate": "2022-03-01T00:00:00.000Z",
                "seriesPrimary": {"asin": "S1", "name": "Mother of Learning", "position": "1"},
                "formatType": "unabridged",
                "language": "english",
                "publisherName": "Podium Audio",
            }
        )

    audnexus = AudnexusProvider(regions=["us", "uk"], transport=httpx.MockTransport(handler), rate_limiter=None)
    book = await audnexus.get_book("B0X")
    await audnexus.aclose()
    assert book is not None
    assert book.release_date == "2022-03-01"
    assert book.region == "uk"
    assert book.series[0].sequence == "1"
    assert book.narrators == ["Jack Voraces"]


# -- Hardcover ----------------------------------------------------------------------------------


async def test_hardcover_resolves_series_by_name_with_author_match() -> None:
    bodies: list[dict[str, Any]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        assert request.headers["authorization"] == "Bearer hc_token"
        body = json.loads(request.content)
        bodies.append(body)
        if "SeriesByName" in body["query"]:
            assert "_ilike" not in body["query"]  # disabled by Hardcover (403)
            return _json({"data": {"search": {"ids": ["1", "2"], "results": {"found": 2, "hits": [
                {"document": {"id": "1", "name": "Cradle", "author_name": "Somebody Else"}},
                {"document": {"id": "2", "name": "Cradle", "author_name": "Will Wight", "books_count": 12}},
            ]}}}})
        assert body["variables"] == {"id": 2}
        return _json({"data": {"series": [{
            "id": 2,
            "name": "Cradle",
            "author": {"name": "Will Wight"},
            "book_series": [
                {"position": 1.0, "book": {"id": 10, "title": "Unsouled", "release_date": "2016-06-01",
                                           "contributions": [{"author": {"name": "Will Wight"}, "contribution": None},
                                                             {"author": {"name": "Travis Baldree"}, "contribution": "Narrator"}],
                                           "editions": [{"id": 99, "asin": "B01H", "isbn_13": None, "release_date": "2016-09-01",
                                                         "publisher": {"name": "Podium Audio"}, "language": {"code2": "en"},
                                                         "edition_format": "Audible Audio"}]}},
                {"position": 1.5, "book": {"id": 11, "title": "Interlude", "contributions": [], "editions": []}},
            ],
        }]}})

    hc = HardcoverProvider("hc_token", transport=httpx.MockTransport(handler), rate_limiter=None)
    series = await hc.resolve_series("Cradle", author="Will Wight")
    await hc.aclose()
    assert series is not None and series.provider_series_id == "2"
    assert bodies[0]["variables"] == {"name": "Cradle"}
    first, second = series.books
    assert first.asin == "B01H" and first.release_date == "2016-09-01"
    assert first.authors == ["Will Wight"] and first.narrators == ["Travis Baldree"]
    assert first.series[0].sequence == "1"
    assert second.series[0].sequence == "1.5"
    assert second.provider_ids["has_audio_edition"] is False


async def test_hardcover_rate_limit_and_errors() -> None:
    hc = HardcoverProvider("Bearer abc", transport=httpx.MockTransport(lambda r: _json({})))
    assert hc.authorization == "Bearer abc"
    assert hc.rate_limiter is not None and hc.rate_limiter.rate == 30 and hc.rate_limiter.per == 60
    await hc.aclose()

    schema_err = HardcoverProvider(
        "k",
        transport=httpx.MockTransport(
            lambda r: _json({"errors": [{"message": "field 'book_series' not found in type: 'series'"}]})
        ),
        rate_limiter=None,
    )
    with pytest.raises(SchemaError):
        await schema_err.get_series(1)
    await schema_err.aclose()

    missing_key = HardcoverProvider("", transport=httpx.MockTransport(lambda r: _json({})), rate_limiter=None)
    result = await missing_key.health_check()
    await missing_key.aclose()
    assert result.status == "broken" and "not configured" in (result.error_message or "")


# -- Apple Books --------------------------------------------------------------------------------


def test_apple_split_series_patterns() -> None:
    title, ref = split_series("Iron Gold: Red Rising Saga, Book 4")
    assert title == "Iron Gold" and ref is not None and ref.name == "Red Rising Saga" and ref.sequence == "4"
    title, ref = split_series("Skyward (Skyward, Book 1)")
    assert title == "Skyward" and ref is not None and ref.sequence == "1"
    assert split_series("Project Hail Mary") == ("Project Hail Mary", None)


async def test_apple_search_groups_by_collection_id() -> None:
    item = {"wrapperType": "audiobook", "collectionId": 5, "collectionName": "Iron Gold: Red Rising Saga, Book 4",
            "artistName": "Pierce Brown", "releaseDate": "2018-01-16T08:00:00Z", "artworkUrl100": "https://x/100x100bb.jpg"}
    apple = AppleBooksProvider(
        regions=["uk"],
        transport=httpx.MockTransport(lambda r: _json({"resultCount": 2, "results": [item, dict(item)]})),
        rate_limiter=None,
    )
    assert apple.country == "gb"
    books = await apple.search("red rising")
    await apple.aclose()
    assert len(books) == 1
    book = books[0]
    assert book.provider_ids["apple_collection_id"] == "5"
    assert book.release_date == "2018-01-16"
    assert book.cover_url == "https://x/600x600bb.jpg"


# -- ABS community ------------------------------------------------------------------------------


async def test_community_circuit_breaker_and_dramatized_source() -> None:
    calls = {"bad": 0}
    sources = (
        CommunitySource("graphicaudio", "https://provider.vito0912.de/graphicaudio", "abs"),
        CommunitySource("podium", "https://provider.vito0912.de/podium", "abs"),
    )

    def handler(request: httpx.Request) -> httpx.Response:
        assert request.headers["authorization"] == "abs"
        assert request.url.params["title"] == request.url.params["query"]
        if "podium" in request.url.path:
            calls["bad"] += 1
            return _json({}, 500)
        return _json({"matches": [{"title": "Dune", "author": "Frank Herbert", "narrator": "Full Cast",
                                    "publishedYear": "2023", "series": [{"series": "Dune", "sequence": "1"}]}]})

    community = ABSCommunityProvider(sources=sources, transport=httpx.MockTransport(handler), sleep=_no_sleep, max_retries=0)
    for _ in range(4):
        results = await community.search("dune")
    assert calls["bad"] == 3  # 4th pass skipped: circuit open
    assert results["podium"] == []
    book = results["graphicaudio"][0]
    assert book.edition_type == "dramatized"
    assert book.release_date is None and book.provider_ids["published_year"] == 2023
    with pytest.raises(CircuitOpenError):
        await community.search_source(sources[1], "dune")
    community.start_pass()
    assert not community.breakers["podium"].is_open

    health = await community.health_check()
    await community.aclose()
    assert health.status == "degraded"
    assert "podium" in (health.error_message or "")


async def test_community_abs_agg_sources_need_token() -> None:
    seen: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request.url.host)
        assert request.headers.get("authorization") in (None, "tok123")
        return _json({"matches": []})

    skipped = ABSCommunityProvider(transport=httpx.MockTransport(handler), rate_limiter=None)
    assert [s.key for s in skipped.sources] == ["audiosilo"]
    health = await skipped.health_check()
    await skipped.aclose()
    assert health.status == "healthy"
    assert health.details["sources"]["graphicaudio"].startswith("skipped")
    assert seen == ["meta.audiosilo.app"]

    seen.clear()
    with_token = ABSCommunityProvider(transport=httpx.MockTransport(handler), auth_token="tok123", rate_limiter=None)
    assert len(with_token.sources) == 4
    await with_token.health_check()
    await with_token.aclose()
    assert seen.count("provider.vito0912.de") == 3


async def test_provider_error_includes_response_body() -> None:
    audible = AudibleProvider(
        transport=httpx.MockTransport(lambda r: _json({"message": "must also provide 'in_plan_timestamp'"}, 400)),
        rate_limiter=None,
    )
    with pytest.raises(ProviderError, match="in_plan_timestamp"):
        await audible.search(keywords="x")
    await audible.aclose()


# -- Google Books / Open Library ----------------------------------------------------------------


async def test_google_books_falls_back_to_open_library_for_description() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.host == "www.googleapis.com":
            assert request.url.params["q"] == "isbn:9780593135204"
            assert "key" not in request.url.params  # never in the URL (httpx logs URLs)
            assert request.headers["x-goog-api-key"] == "gkey"
            return _json({"totalItems": 1, "items": [{"volumeInfo": {"imageLinks": {"thumbnail": "http://g/c.jpg"}}}]})
        return _json({"covers": [1], "description": {"type": "/type/text", "value": "A lone astronaut."}})

    google = GoogleBooksProvider("gkey", transport=httpx.MockTransport(handler), rate_limiter=None)
    info = await google.lookup("978-0-593-13520-4")
    await google.aclose()
    assert info is not None
    assert info.cover_url == "https://g/c.jpg"
    assert info.description == "A lone astronaut."
    assert info.source == "google_books"


# -- editions & guardrails ----------------------------------------------------------------------


def test_edition_detection_rules() -> None:
    assert detect_edition_type(publisher="GraphicAudio, LLC") == "dramatized"
    # Soundbooth also publishes standard editions (Dungeon Crawler Carl), so publisher alone is not enough.
    assert detect_edition_type(publisher="Soundbooth Theater") == "standard"
    assert detect_edition_type(publisher="Soundbooth Theater", title="Dune (Full Cast Edition)") == "dramatized"
    assert detect_edition_type(format_type="Dramatized Adaptation") == "dramatized"
    assert detect_edition_type(title="Dune (Full Cast Edition)") == "dramatized"
    assert detect_edition_type(community_source="soundbooththeater") == "dramatized"
    assert detect_edition_type(publisher="Podium Audio", format_type="unabridged", title="Dune") == "standard"


def test_language_and_abridged_guardrails() -> None:
    assert is_abridged("abridged") is True
    assert is_abridged("unabridged") is False
    assert is_abridged(None, "Dune (Abridged)") is True
    ok = ProviderBook("audible", "X", language="english", format_type="unabridged")
    assert passes_guardrails(ok, ["en"]) is True
    assert passes_guardrails(ProviderBook("audible", "X", language="german"), ["en"]) is False
    assert passes_guardrails(ProviderBook("audible", "X", language="en-GB"), ["en"]) is True
    assert passes_guardrails(ProviderBook("audible", "X", is_abridged=True), ["en"]) is False
    assert passes_guardrails(ProviderBook("hardcover", "X"), ["en"]) is True  # unknown language passes


# -- health persistence -------------------------------------------------------------------------


def _healthy_handler(request: httpx.Request) -> httpx.Response:
    host = request.url.host
    if host.startswith("api.audible"):
        return _json({"product": audible_product("B08G9PRS1K", "Project Hail Mary")})
    if host == "api.audnex.us":
        return _json({"asin": "B08G9PRS1K", "title": "Project Hail Mary", "authors": [], "releaseDate": "2021-05-04T00:00:00.000Z"})
    if host == "api.hardcover.app":
        return _json({"data": {"me": [{"id": 1}]}})
    if host == "itunes.apple.com":
        return _json({"resultCount": 1, "results": [{"collectionId": 1, "collectionName": "Project Hail Mary"}]})
    if host in ("provider.vito0912.de", "meta.audiosilo.app"):
        return _json({"matches": []})
    if host == "www.googleapis.com":
        return _json({"totalItems": 1, "items": [{"volumeInfo": {}}]})
    if host == "abs.example.com":
        return _json({"id": "lib1", "name": "Audiobooks", "mediaType": "book"})
    return _json({}, 404)


def _settings(tmp_path: Path) -> Settings:
    return Settings(
        _env_file=None,
        ABS_URL="https://abs.example.com",
        ABS_API_TOKEN="tok",
        ABS_LIBRARY_ID="lib1",
        HARDCOVER_API_KEY="hc",
        GOOGLE_BOOKS_API_KEY="g",
        AUDIBLE_REGIONS="us,uk",
        SQLITE_DB_PATH=str(tmp_path / "tracker.db"),
    )


async def test_run_health_checks_all_healthy(tmp_path: Path) -> None:
    cfg = _settings(tmp_path)
    results = await run_health_checks(
        settings=cfg, transport=httpx.MockTransport(_healthy_handler), provider_kwargs={"rate_limiter": None}
    )
    assert {r.provider_name: r.status for r in results} == {
        "abs": "healthy", "audible": "healthy", "audnexus": "healthy", "hardcover": "healthy",
        "apple_books": "healthy", "abs_community": "healthy", "google_books": "healthy",
    }
    async with open_db(cfg.db_path) as conn:
        cursor = await conn.execute("SELECT COUNT(*) AS n FROM provider_health WHERE status = 'healthy' AND last_healthy_at IS NOT NULL")
        assert (await cursor.fetchone())["n"] == 7
        cursor = await conn.execute("SELECT COUNT(*) AS n FROM notifications_log")
        assert (await cursor.fetchone())["n"] == 0


async def test_provider_degraded_queued_once_per_outage(tmp_path: Path) -> None:
    cfg = _settings(tmp_path)
    await run_health_checks(settings=cfg, transport=httpx.MockTransport(_healthy_handler), provider_kwargs={"rate_limiter": None})

    broken = HealthResult("audible", "broken", 200, False, "audible: missing field 'product.title'")
    degraded = HealthResult("audible", "degraded", 503, True, "HTTP 503")
    healthy = HealthResult("audible", "healthy", 200)

    async with open_db(cfg.db_path) as conn:
        assert await record_provider_health(conn, broken) is True
        assert await record_provider_health(conn, degraded) is False  # same outage episode
        await conn.commit()
        cursor = await conn.execute("SELECT * FROM provider_health WHERE provider_name = 'audible'")
        row = await cursor.fetchone()
        assert row["status"] == "degraded" and row["http_status"] == 503
        cursor = await conn.execute("SELECT * FROM notifications_log WHERE event_type = 'provider_degraded'")
        rows = await cursor.fetchall()
        assert len(rows) == 1
        assert rows[0]["dedupe_key"].startswith("degraded:audible:")
        assert rows[0]["delivery_status"] == "queued"
        assert json.loads(rows[0]["payload"])["schema_valid"] is False

        # Recovery then a new failure is a new episode -> second alert. Pin the recovery
        # timestamp so it differs from the first episode even within the same second.
        assert await record_provider_health(conn, healthy) is False
        await conn.execute("UPDATE provider_health SET last_healthy_at = '2099-01-01 00:00:00' WHERE provider_name = 'audible'")
        assert await record_provider_health(conn, broken) is True
        await conn.commit()
        cursor = await conn.execute("SELECT COUNT(*) AS n FROM notifications_log WHERE event_type = 'provider_degraded'")
        assert (await cursor.fetchone())["n"] == 2


async def test_schema_drift_during_health_run_marks_schema_invalid(tmp_path: Path) -> None:
    cfg = _settings(tmp_path)

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.host == "api.audnex.us":
            return _json({"asin": "B08G9PRS1K"})  # title/authors/releaseDate gone
        return _healthy_handler(request)

    preview = await run_health_checks(
        settings=cfg, transport=httpx.MockTransport(handler), provider_kwargs={"rate_limiter": None}, persist=False
    )
    assert not cfg.db_path.exists()  # --no-db path writes nothing
    assert all(r.latency_ms is not None for r in preview)
    results = await run_health_checks(settings=cfg, transport=httpx.MockTransport(handler), provider_kwargs={"rate_limiter": None})
    by_name = {r.provider_name: r for r in results}
    assert by_name["audnexus"].status == "broken" and by_name["audnexus"].schema_valid is False
    async with open_db(cfg.db_path) as conn:
        cursor = await conn.execute("SELECT schema_valid, status FROM provider_health WHERE provider_name = 'audnexus'")
        row = await cursor.fetchone()
        assert (row["schema_valid"], row["status"]) == (0, "broken")
        cursor = await conn.execute("SELECT dedupe_key FROM notifications_log")
        assert [r["dedupe_key"] for r in await cursor.fetchall()] == ["degraded:audnexus:never"]
