"""Edition detection (standard vs dramatized) and language / abridged guardrails."""

from __future__ import annotations

import re
from collections.abc import Iterable

from backend.normalize import normalize_text
from backend.providers.models import ProviderBook

# Publishers whose catalogue is entirely full-cast / dramatized productions.
# Soundbooth Theater is deliberately NOT here although PLAN_V3 lists it: it also publishes
# standard single-narrator editions (e.g. Dungeon Crawler Carl, read by Jeff Hays), which would
# then be hidden from a "standard" series. Its dramatized titles are still caught by the
# format/title markers and by the /soundbooththeater community provider.
DRAMATIZED_PUBLISHERS: tuple[str, ...] = (
    "graphicaudio",
    "graphic audio",
)

# Markers found in Audible format_type, titles and subtitles.
DRAMATIZED_MARKERS: tuple[str, ...] = (
    "dramatized adaptation",
    "dramatised adaptation",
    "dramatized",
    "dramatised",
    "full cast",
    "full-cast",
    "audio drama",
    "audio movie",
)

# ABS community provider paths that only ever return dramatized editions.
DRAMATIZED_COMMUNITY_SOURCES: frozenset[str] = frozenset({"graphicaudio", "soundbooththeater"})

# Audible's stand-ins for books it doesn't sell (publisher "ZZZ - Series Advisor Placeholder").
_PLACEHOLDER_PUBLISHER = "series advisor placeholder"

_ABRIDGED_RE = re.compile(r"\babridged\b", re.IGNORECASE)
_UNABRIDGED_RE = re.compile(r"\bunabridged\b", re.IGNORECASE)

# Audible reports language as an English word; other providers use ISO 639-1 codes.
LANGUAGE_ALIASES: dict[str, str] = {
    "english": "en",
    "eng": "en",
    "en-us": "en",
    "en-gb": "en",
    "en_us": "en",
    "en_gb": "en",
    "german": "de",
    "deutsch": "de",
    "french": "fr",
    "spanish": "es",
    "italian": "it",
    "japanese": "ja",
}


def detect_edition_type(
    publisher: str | None = None,
    format_type: str | None = None,
    title: str | None = None,
    subtitle: str | None = None,
    community_source: str | None = None,
) -> str:
    """Return ``'dramatized'`` when any PLAN_V3 Step B.3 rule matches, else ``'standard'``."""
    if community_source and community_source.lower() in DRAMATIZED_COMMUNITY_SOURCES:
        return "dramatized"

    norm_publisher = normalize_text(publisher)
    if norm_publisher and any(normalize_text(p) in norm_publisher for p in DRAMATIZED_PUBLISHERS):
        return "dramatized"

    for text in (format_type, title, subtitle):
        lowered = (text or "").lower()
        if lowered and any(marker in lowered for marker in DRAMATIZED_MARKERS):
            return "dramatized"
    return "standard"


def apply_edition_type(book: ProviderBook, community_source: str | None = None) -> ProviderBook:
    book.edition_type = detect_edition_type(
        publisher=book.publisher,
        format_type=book.format_type,
        title=book.title,
        subtitle=book.subtitle,
        community_source=community_source,
    )
    return book


def normalize_language(language: str | None) -> str | None:
    if not language:
        return None
    key = language.strip().lower()
    return LANGUAGE_ALIASES.get(key, key[:2] if len(key) > 2 and key[2] in "-_" else key)


def is_abridged(format_type: str | None, title: str | None = None, subtitle: str | None = None) -> bool:
    """True when the edition is explicitly abridged (``unabridged`` does not count)."""
    for text in (format_type, title, subtitle):
        if not text:
            continue
        if _ABRIDGED_RE.search(text) and not _UNABRIDGED_RE.search(text):
            return True
    return False


def is_placeholder(book: ProviderBook) -> bool:
    """True for a listing Audible made up to fill a gap in a series: never sold, no audio."""
    return _PLACEHOLDER_PUBLISHER in normalize_text(book.publisher)


def passes_guardrails(book: ProviderBook, allowed_languages: Iterable[str]) -> bool:
    """Apply ALLOWED_LANGUAGES, the abridged rejection and the placeholder rejection. Unknown
    language passes."""
    if is_placeholder(book):
        return False
    allowed = {normalize_language(lang) for lang in allowed_languages if lang}
    lang = normalize_language(book.language)
    if allowed and lang is not None and lang not in allowed:
        return False
    abridged = book.is_abridged if book.is_abridged is not None else is_abridged(
        book.format_type, book.title, book.subtitle
    )
    return not abridged
