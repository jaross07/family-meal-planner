"""Session 2 CLI verifier: live provider health and Audible response-group check.

Usage (from series-tracker/):
    python -m backend.verify_s2                   # probe all providers, write provider_health
    python -m backend.verify_s2 --no-db           # probe only, print results
    python -m backend.verify_s2 --audible-groups  # confirm price/plan response groups live
"""

from __future__ import annotations

import argparse
import asyncio
import json
import sys
from typing import Any

from backend.config import get_settings
from backend.health import run_health_checks
from backend.providers.audible import (
    DEAL_GROUP_CANDIDATES,
    HEALTH_PROBE_ASIN,
    PLUS_SEARCH_PLAN,
    PLUS_SEARCH_SINCE,
    AudibleProvider,
    parse_plus,
    parse_price,
)
from backend.providers.base import HealthResult, ProviderError


def _print_results(results: list[HealthResult]) -> None:
    print(f"{'provider':<14} {'status':<9} {'http':<5} {'schema':<7} {'ms':>7}  detail")
    for r in results:
        detail = r.error_message or json.dumps(r.details, default=str)
        print(
            f"{r.provider_name:<14} {r.status:<9} {str(r.http_status or ''):<5} "
            f"{'ok' if r.schema_valid else 'BAD':<7} {r.latency_ms or 0:>7.0f}  {detail[:120]}"
        )


async def probe_only() -> list[HealthResult]:
    return await run_health_checks(persist=False)


async def check_audible_groups(asin: str) -> int:
    """Request each candidate deal group alone and report what it returns, per region."""
    cfg = get_settings()
    audible = AudibleProvider(regions=cfg.audible_regions_list)
    exit_code = 0
    try:
        for region in audible.regions:
            print(f"\n== Audible {region} ({asin}) ==")
            for group in DEAL_GROUP_CANDIDATES:
                try:
                    resp = await audible.request(
                        "GET",
                        f"{audible.base_url(region)}/products/{asin}",
                        params={"response_groups": f"product_attrs,product_desc,{group}"},
                    )
                except ProviderError as exc:
                    print(f"  {group:<22} REJECTED ({exc.http_status}) {exc}")
                    continue
                product: dict[str, Any] = (resp.json() or {}).get("product") or {}
                base_keys = {"asin", "title", "authors", "release_date", "publisher_name", "language",
                             "format_type", "content_type", "content_delivery_type", "merchandising_summary",
                             "runtime_length_min", "subtitle", "issue_date", "publication_datetime", "sku", "sku_lite",
                             "is_adult_product", "is_listenable", "is_purchasability_suppressed",
                             "is_vvab", "has_children", "is_pdf_url_available", "publication_name",
                             "is_world_rights", "format", "language", "release_date"}
                extra = sorted(k for k in product if k not in base_keys)
                print(f"  {group:<22} ok, adds keys: {', '.join(extra) or '(none)'}")
                if "price" in product:
                    print(f"    price      -> {json.dumps(product['price'], default=str)[:400]}")
                    print(f"    parsed     -> list/sale/currency = {parse_price(product)}")
                if "plans" in product:
                    names = [p.get("plan_name") for p in product["plans"] if isinstance(p, dict)]
                    print(f"    plan_names -> {names}")
                    print(f"    parsed     -> audible_plus = {parse_plus(product)}")
        region = audible.regions[0]
        print(f"\n== Plus catalog sample ({region}, plan={PLUS_SEARCH_PLAN}) ==")
        try:
            payload = await audible.get_json(
                f"{audible.base_url(region)}/products",
                params={
                    "plan": PLUS_SEARCH_PLAN,
                    "in_plan_timestamp": PLUS_SEARCH_SINCE,
                    "num_results": 5,
                    "response_groups": "product_attrs,product_desc,product_plans",
                },
            )
            for product in payload.get("products") or []:
                names = [p.get("plan_name") for p in product.get("plans") or [] if isinstance(p, dict)]
                print(f"  {product.get('asin')}  {str(product.get('title'))[:40]:<40}  plus={parse_plus(product)}  plans={names}")
            if not payload.get("products"):
                print(f"  no products; raw: {json.dumps(payload)[:300]}")
        except ProviderError as exc:
            print(f"  rejected: {exc}")

        print("\n== UK search sample (title=Project Hail Mary) ==")
        try:
            raw = await audible.get_json(
                f"{audible.base_url('uk')}/products",
                params={"title": "Project Hail Mary", "author": "Andy Weir", "num_results": 3,
                        "response_groups": "product_attrs,product_desc"},
            )
            for product in raw.get("products") or []:
                print(f"  {product.get('asin')}  title={product.get('title')!r}  keys={sorted(product)}")
            print(f"  total_results={raw.get('total_results')}")
        except ProviderError as exc:
            print(f"  rejected: {exc}")
    except ProviderError as exc:
        print(f"Audible unreachable: {exc}")
        exit_code = 1
    finally:
        await audible.aclose()
    print(
        "\nEvery Plus sample row should read plus=True. If any reads False, send the plan names "
        "so PLUS_PLAN_MARKERS in backend/providers/audible.py can be updated."
    )
    return exit_code


async def main_async(args: argparse.Namespace) -> int:
    if args.audible_groups:
        return await check_audible_groups(args.asin)
    if args.no_db:
        results = await probe_only()
    else:
        results = await run_health_checks()
    _print_results(results)
    return 0 if all(r.status != "broken" for r in results) else 1


def main() -> int:
    parser = argparse.ArgumentParser(description="Verify Session 2 provider clients and health probes")
    parser.add_argument("--no-db", action="store_true", help="Probe providers without writing provider_health")
    parser.add_argument("--audible-groups", action="store_true", help="Confirm Audible price/plan response groups")
    parser.add_argument("--asin", default=HEALTH_PROBE_ASIN, help="ASIN used for --audible-groups")
    return asyncio.run(main_async(parser.parse_args()))


if __name__ == "__main__":
    sys.exit(main())
