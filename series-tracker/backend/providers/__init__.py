"""Upstream metadata provider clients (PLAN_V3 Session 2)."""

from __future__ import annotations

from typing import Any

import httpx

from backend.config import Settings
from backend.providers.abs_community import ABSCommunityProvider
from backend.providers.apple_books import AppleBooksProvider
from backend.providers.audible import AudibleProvider
from backend.providers.audnexus import AudnexusProvider
from backend.providers.base import BaseProvider, HealthResult, ProviderError, SchemaError
from backend.providers.google_books import GoogleBooksProvider
from backend.providers.hardcover import HardcoverProvider
from backend.providers.models import ProviderBook, ProviderSeries, SeriesRef

# Order matches the waterfall in PLAN_V3 Section 1 and the provider_health vocabulary.
PROVIDER_NAMES: tuple[str, ...] = (
    "audible",
    "audnexus",
    "hardcover",
    "apple_books",
    "abs_community",
    "google_books",
)


def build_providers(
    settings: Settings,
    transport: httpx.AsyncBaseTransport | None = None,
    **kwargs: Any,
) -> dict[str, BaseProvider]:
    """Instantiate every metadata provider from settings. Callers must ``aclose()`` them."""
    regions = settings.audible_regions_list or ["us"]
    return {
        "audible": AudibleProvider(regions=regions, transport=transport, **kwargs),
        "audnexus": AudnexusProvider(regions=regions, transport=transport, **kwargs),
        "hardcover": HardcoverProvider(settings.HARDCOVER_API_KEY, transport=transport, **kwargs),
        "apple_books": AppleBooksProvider(regions=regions, transport=transport, **kwargs),
        "abs_community": ABSCommunityProvider(
            transport=transport, auth_token=settings.ABS_COMMUNITY_AUTH, **kwargs
        ),
        "google_books": GoogleBooksProvider(settings.GOOGLE_BOOKS_API_KEY, transport=transport, **kwargs),
    }


__all__ = [
    "ABSCommunityProvider",
    "AppleBooksProvider",
    "AudibleProvider",
    "AudnexusProvider",
    "BaseProvider",
    "GoogleBooksProvider",
    "HardcoverProvider",
    "HealthResult",
    "PROVIDER_NAMES",
    "ProviderBook",
    "ProviderError",
    "ProviderSeries",
    "SchemaError",
    "SeriesRef",
    "build_providers",
]
