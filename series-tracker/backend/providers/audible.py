"""Audible unauthenticated catalog API client (primary tier).

Covers product lookup by ASIN (with regional fallback across ``AUDIBLE_REGIONS``), batch lookup,
series parent -> children resolution, title/author/narrator search with pagination, and the
price / Audible Plus capture used for Wanted and Upcoming books.
"""

from __future__ import annotations

from collections.abc import Iterable, Sequence
from typing import Any

import httpx

from backend.providers.base import (
    BaseProvider,
    HealthResult,
    ProviderError,
    SchemaError,
    TokenBucket,
    require,
)
from backend.providers.editions import apply_edition_type, is_abridged
from backend.providers.models import ProviderBook, ProviderSeries, SeriesRef

REGION_HOSTS: dict[str, str] = {
    "us": "api.audible.com",
    "uk": "api.audible.co.uk",
    "ca": "api.audible.ca",
    "au": "api.audible.com.au",
    "de": "api.audible.de",
    "fr": "api.audible.fr",
    "it": "api.audible.it",
    "es": "api.audible.es",
    "in": "api.audible.in",
    "jp": "api.audible.co.jp",
}

# Region -> country code used in distribution_rights_region.
REGION_COUNTRY: dict[str, str] = {r: ("GB" if r == "uk" else r.upper()) for r in REGION_HOSTS}

# -- Response groups --------------------------------------------------------------------------
# Base groups used for every product lookup (PLAN_V3 Step B.1). Note: `title` is only returned
# when product_desc is requested, so every lookup that needs a title must include it.
BASE_RESPONSE_GROUPS: tuple[str, ...] = (
    "product_attrs",
    "product_desc",
    "product_extended_attrs",
    "contributors",
    "media",
    "relationships",
    "series",
)

# The ASIN-batch form of /catalog/products rejects "series" and "price", and the search form
# rejects "relationships" (an invalid group fails the whole request), so each call shape has
# its own list. Source: audible.readthedocs.io "External Audible API".
# "customer_rights" adds distribution_rights_region, the countries a listing may be sold in. The US
# store returns UK editions like its own, so this is the only sign of one (seen live 2026-12-24).
BATCH_RESPONSE_GROUPS: tuple[str, ...] = (
    *(g for g in BASE_RESPONSE_GROUPS if g != "series"), "customer_rights")
SEARCH_RESPONSE_GROUPS: tuple[str, ...] = tuple(g for g in BASE_RESPONSE_GROUPS if g != "relationships")

# Price / plan groups for Wanted + Upcoming books (PLAN_V3 Step B.2).
# "price", "product_plans" and "product_plan_details" are the documented groups for
# GET /1.0/catalog/products/{asin}. Their payload shape (price.list_price / price.lowest_price,
# plans[].plan_name) was confirmed live on 2026-12-19 from the OCI VM:
#   * price -> {"list_price": {"base", "currency_code", "type": "list"}, "lowest_price": {...}};
#     with no discount lowest_price equals list_price and has type "list".
#   * product_plans -> plans[].plan_name (e.g. "AccessViaMusic"); "plans" is rejected with 400.
#   * The UK storefront accepts both groups but returns no price/plans unauthenticated, so deal
#     data only comes from the US store.
# Plus plan_name markers are still unconfirmed against a Plus title:
# `python -m backend.verify_s2 --audible-groups` also prints a sample of Plus-catalog titles.
PRICE_RESPONSE_GROUP = "price"
PLAN_RESPONSE_GROUP = "product_plans"
DEAL_RESPONSE_GROUPS: tuple[str, ...] = (PRICE_RESPONSE_GROUP, PLAN_RESPONSE_GROUP)
DEAL_GROUPS_VERIFIED_ON: str | None = "2026-12-19"  # last successful live verification
PLUS_MARKERS_VERIFIED_ON: str | None = None

# Candidates probed by verify_s2 when the names above stop returning data
# ("plans" was rejected with HTTP 400 on 2026-12-19, so it is no longer probed).
DEAL_GROUP_CANDIDATES: tuple[str, ...] = (
    "price",
    "product_plans",
    "product_plan_details",
    "customer_rights",
)
# Search filter for Plus-catalog titles, used to sample real Plus plan names. The API's plan enum
# (seen in a 400 on 2026-12-19) includes "US Minerva", and any plan filter also requires
# in_plan_timestamp.
PLUS_SEARCH_PLAN = "US Minerva"
PLUS_SEARCH_SINCE = "2020-01-01T00:00:00Z"

# plan_name substrings that mean "included with Audible Plus" (internally codenamed Minerva/AYCE).
PLUS_PLAN_MARKERS: tuple[str, ...] = ("minerva", "ayce", "plus")

SEARCH_PAGE_SIZE = 50
NARRATOR_SCAN_MAX_PAGES = 2
BATCH_SIZE = 40

# A well-known, long-lived ASIN used for health probes (Project Hail Mary, US + UK).
HEALTH_PROBE_ASIN = "B08G9PRS1K"


class AudibleProvider(BaseProvider):
    name = "audible"
    ALLOWED_HOSTS = tuple(REGION_HOSTS.values())

    def __init__(
        self,
        regions: Sequence[str] = ("us",),
        transport: httpx.AsyncBaseTransport | None = None,
        **kwargs: Any,
    ) -> None:
        kwargs.setdefault("rate_limiter", TokenBucket(rate=60, per=60))
        super().__init__(transport, **kwargs)
        cleaned = [r.lower() for r in regions if r and r.lower() in REGION_HOSTS]
        self.regions: list[str] = cleaned or ["us"]

    # -- URL helpers -------------------------------------------------------------------------

    @staticmethod
    def base_url(region: str) -> str:
        return f"https://{REGION_HOSTS[region]}/1.0/catalog"

    @staticmethod
    def _groups(extra: Iterable[str] = (), base: Iterable[str] = BASE_RESPONSE_GROUPS) -> str:
        return ",".join(dict.fromkeys((*base, *extra)))

    # -- product lookup ----------------------------------------------------------------------

    async def get_product_raw(
        self, asin: str, region: str, response_groups: str | None = None
    ) -> dict[str, Any] | None:
        """Return the raw ``product`` object, or None when this region does not sell it."""
        resp = await self.request(
            "GET",
            f"{self.base_url(region)}/products/{asin}",
            params={"response_groups": response_groups or self._groups()},
            allow_404=True,
        )
        if resp.status_code == 404:
            return None
        payload = self.parse_json(resp)
        product = require(self.name, payload, "product", dict)
        # Unavailable titles come back as a stub holding only the ASIN.
        if not product.get("title"):
            return None
        return product

    async def get_product(
        self, asin: str, include_deals: bool = False
    ) -> ProviderBook | None:
        """Look up an ASIN in each configured region in order; first hit wins."""
        groups = self._groups(DEAL_RESPONSE_GROUPS if include_deals else ())
        for region in self.regions:
            product = await self.get_product_raw(asin, region, groups)
            if product is not None:
                return parse_product(product, region)
        return None

    async def get_products(
        self, asins: Sequence[str], include_deals: bool = False
    ) -> dict[str, ProviderBook]:
        """Batch lookup. ASINs missing from the first region are retried in the next.

        The batch endpoint cannot return prices, so with ``include_deals`` each ASIN is
        looked up individually (Wanted/Upcoming books only, per PLAN_V3 Step B.2).
        """
        if include_deals:
            out: dict[str, ProviderBook] = {}
            for asin in dict.fromkeys(a for a in asins if a):
                book = await self.get_product(asin, include_deals=True)
                if book is not None:
                    out[asin] = book
            return out
        groups = self._groups(base=BATCH_RESPONSE_GROUPS)
        found: dict[str, ProviderBook] = {}
        remaining = list(dict.fromkeys(a for a in asins if a))
        for region in self.regions:
            if not remaining:
                break
            for start in range(0, len(remaining), BATCH_SIZE):
                chunk = remaining[start : start + BATCH_SIZE]
                payload = await self.get_json(
                    f"{self.base_url(region)}/products",
                    params={"asins": ",".join(chunk), "response_groups": groups},
                )
                products = require(self.name, payload, "products", list)
                for product in products:
                    if isinstance(product, dict) and product.get("title") and product.get("asin"):
                        found.setdefault(product["asin"], parse_product(product, region))
            remaining = [a for a in remaining if a not in found]
        return found

    # -- series ------------------------------------------------------------------------------

    async def get_series(self, series_asin: str) -> ProviderSeries | None:
        """Resolve a series parent ASIN to its ordered children."""
        for region in self.regions:
            # `title` only comes back with product_desc (confirmed live 2026-12-19).
            parent = await self.get_product_raw(
                series_asin, region, "product_attrs,product_desc,relationships"
            )
            if parent is None:
                continue
            children = [
                rel
                for rel in parent.get("relationships") or []
                if rel.get("relationship_to_product") == "child"
                and rel.get("relationship_type") in ("series", None)
                and rel.get("asin")
            ]
            children.sort(key=lambda r: _sort_key(r.get("sort"), r.get("sequence")))
            books_by_asin = await self.get_products([c["asin"] for c in children])
            series = ProviderSeries(
                source_provider="audible",
                name=parent.get("title") or "",
                provider_series_id=series_asin,
            )
            for rel in children:
                book = books_by_asin.get(rel["asin"])
                if book is None:
                    continue
                # Make sure the child carries this series' sequence even if its own payload
                # lists a different primary series first.
                if not any(s.provider_series_id == series_asin for s in book.series):
                    book.series.insert(
                        0, SeriesRef(series.name, _clean_seq(rel.get("sequence")), series_asin)
                    )
                series.books.append(book)
            return series
        return None

    # -- search ------------------------------------------------------------------------------

    async def search(
        self,
        *,
        title: str | None = None,
        author: str | None = None,
        narrator: str | None = None,
        keywords: str | None = None,
        sort_by: str | None = None,
        max_pages: int = 1,
        page_size: int = SEARCH_PAGE_SIZE,
        region: str | None = None,
    ) -> list[ProviderBook]:
        """Catalog search over ``max_pages`` pages; stops early when a page comes back short."""
        params: dict[str, Any] = {
            "num_results": page_size,
            "response_groups": self._groups(base=SEARCH_RESPONSE_GROUPS),
        }
        for key, value in (("title", title), ("author", author), ("narrator", narrator), ("keywords", keywords)):
            if value:
                params[key] = value
        if sort_by:
            params["products_sort_by"] = sort_by
        target_region = region or self.regions[0]

        results: list[ProviderBook] = []
        for page in range(1, max_pages + 1):
            # Audible numbers search pages from 0 (confirmed live 2026-12-19); `page` here is 1-based.
            payload = await self.get_json(
                f"{self.base_url(target_region)}/products", params={**params, "page": page - 1}
            )
            products = require(self.name, payload, "products", list)
            for product in products:
                if isinstance(product, dict) and product.get("title") and product.get("asin"):
                    results.append(parse_product(product, target_region))
            total = payload.get("total_results")
            if len(products) < page_size:
                break
            if isinstance(total, int) and page * page_size >= total:
                break
        return results

    async def search_by_narrator(
        self, narrator: str, max_pages: int = NARRATOR_SCAN_MAX_PAGES
    ) -> list[ProviderBook]:
        """Narrator new-release scan (PLAN_V3 Step B2): newest first, first 2 pages."""
        return await self.search(narrator=narrator, sort_by="-ReleaseDate", max_pages=max_pages)

    # -- health ------------------------------------------------------------------------------

    async def health_check(self) -> HealthResult:
        async def probe() -> dict[str, Any]:
            region = self.regions[0]
            payload = await self.get_json(
                f"{self.base_url(region)}/products/{HEALTH_PROBE_ASIN}",
                params={"response_groups": self._groups()},
            )
            validate_product_schema(payload)
            return {"region": region, "asin": HEALTH_PROBE_ASIN}

        return await self._timed_probe(probe)


# -- parsing ----------------------------------------------------------------------------------


def validate_product_schema(payload: Any) -> None:
    """Assert the fields the catalog sync depends on are present on a full product payload."""
    require("audible", payload, "product", dict)
    require("audible", payload, "product.asin", str)
    require("audible", payload, "product.title", str)
    require("audible", payload, "product.authors", list)
    require("audible", payload, "product.release_date", str)
    product = payload["product"]
    if "narrators" in product:
        require("audible", payload, "product.narrators", list)
    if "relationships" in product:
        require("audible", payload, "product.relationships", list)


def _clean_seq(value: Any) -> str | None:
    if value is None:
        return None
    text = str(value).strip()
    return text or None


def _sort_key(sort: Any, sequence: Any) -> tuple[float, str]:
    for candidate in (sort, sequence):
        try:
            return float(str(candidate).split("-")[0]), ""
        except (TypeError, ValueError):
            continue
    return float("inf"), str(sequence or "")


def _names(people: Any) -> list[str]:
    if not isinstance(people, list):
        return []
    return [p["name"].strip() for p in people if isinstance(p, dict) and (p.get("name") or "").strip()]


def _series_refs(product: dict[str, Any]) -> list[SeriesRef]:
    refs: list[SeriesRef] = []
    seen: set[str] = set()
    for rel in product.get("relationships") or []:
        if (
            isinstance(rel, dict)
            and rel.get("relationship_to_product") == "parent"
            and rel.get("relationship_type") == "series"
            and rel.get("asin") not in seen
        ):
            seen.add(rel.get("asin"))
            refs.append(SeriesRef(rel.get("title") or "", _clean_seq(rel.get("sequence")), rel.get("asin")))
    for entry in product.get("series") or []:
        if isinstance(entry, dict) and entry.get("asin") not in seen:
            seen.add(entry.get("asin"))
            refs.append(SeriesRef(entry.get("title") or "", _clean_seq(entry.get("sequence")), entry.get("asin")))
    return refs


def _cover(product: dict[str, Any]) -> str | None:
    images = product.get("product_images")
    if isinstance(images, dict) and images:
        best = max(images, key=lambda k: int(k) if str(k).isdigit() else 0)
        return images[best]
    return None


def parse_price(product: dict[str, Any]) -> tuple[float | None, float | None, str | None]:
    """Return (list_price, sale_price, currency). Sale is None unless genuinely discounted.

    Member-only pricing (lowest_price.type == 'member') is not treated as a sale.
    """
    price = product.get("price")
    if not isinstance(price, dict):
        return None, None, None
    list_price = price.get("list_price") if isinstance(price.get("list_price"), dict) else {}
    lowest = price.get("lowest_price") if isinstance(price.get("lowest_price"), dict) else {}
    base = list_price.get("base")
    currency = list_price.get("currency_code") or lowest.get("currency_code")
    sale: float | None = None
    low_base = lowest.get("base")
    if (
        isinstance(low_base, (int, float))
        and isinstance(base, (int, float))
        and low_base < base
        and (lowest.get("type") or "").lower() not in ("member",)
    ):
        sale = float(low_base)
    # The API returns float32 noise (25.219999313354492); prices are cents.
    list_value = round(float(base), 2) if isinstance(base, (int, float)) else None
    return list_value, (round(sale, 2) if sale is not None else None), currency


def parse_plus(product: dict[str, Any]) -> bool | None:
    """True if any plan marks the title as included with Audible Plus; None if plans absent."""
    if product.get("is_ayce") is True:
        return True
    plans = product.get("plans")
    if not isinstance(plans, list):
        return False if product.get("is_ayce") is False else None
    for plan in plans:
        name = (plan.get("plan_name") or "").lower() if isinstance(plan, dict) else ""
        if any(marker in name for marker in PLUS_PLAN_MARKERS):
            return True
    return False


def _release_date(product: dict[str, Any]) -> str | None:
    """release_date, unless it is the 2200-01-01 style placeholder while issue_date holds a real
    date (seen on region-locked listings of long-released books)."""
    release = product.get("release_date")
    issue = product.get("issue_date")
    def year(value: Any) -> int | None:
        try:
            return int(str(value)[:4])
        except (TypeError, ValueError):
            return None
    if release and (year(release) or 0) >= 2100 and issue and (year(issue) or 9999) < 2100:
        return issue
    return release or issue


def _minutes(value: Any) -> int | None:
    try:
        minutes = int(value)
    except (TypeError, ValueError):
        return None
    return minutes if minutes > 0 else None


def parse_product(product: dict[str, Any], region: str | None = None) -> ProviderBook:
    title = (product.get("title") or "").strip()
    subtitle = (product.get("subtitle") or "").strip() or None
    format_type = product.get("format_type")
    price_list, price_sale, currency = parse_price(product)
    book = ProviderBook(
        source_provider="audible",
        title=title,
        subtitle=subtitle,
        authors=_names(product.get("authors")),
        narrators=_names(product.get("narrators")),
        series=_series_refs(product),
        asin=product.get("asin"),
        isbn=product.get("isbn"),
        publisher=product.get("publisher_name"),
        release_date=_release_date(product),
        language=product.get("language"),
        format_type=format_type,
        is_abridged=is_abridged(format_type, title, subtitle),
        description=product.get("merchandising_summary") or product.get("publisher_summary"),
        cover_url=_cover(product),
        provider_ids={
            "audible_author_asins": [
                a.get("asin") for a in product.get("authors") or [] if isinstance(a, dict) and a.get("asin")
            ],
            "content_delivery_type": product.get("content_delivery_type"),
        },
        region=region,
        sale_countries=[str(c) for c in product.get("distribution_rights_region") or []] or None,
        audible_plus=parse_plus(product) if ("plans" in product or "is_ayce" in product) else None,
        price_list=price_list,
        price_sale=price_sale,
        price_currency=currency,
        runtime_minutes=_minutes(product.get("runtime_length_min")),
    )
    return apply_edition_type(book)


__all__ = [
    "AudibleProvider",
    "BASE_RESPONSE_GROUPS",
    "DEAL_GROUP_CANDIDATES",
    "DEAL_RESPONSE_GROUPS",
    "PLAN_RESPONSE_GROUP",
    "PRICE_RESPONSE_GROUP",
    "REGION_HOSTS",
    "parse_price",
    "parse_plus",
    "parse_product",
    "validate_product_schema",
    "ProviderError",
    "SchemaError",
]
