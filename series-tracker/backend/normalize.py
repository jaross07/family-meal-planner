"""Normalization and sequence parsing helpers."""

from __future__ import annotations

import re
import unicodedata

OMNIBUS_RANGE_RE = re.compile(r"^(\d+(?:\.\d+)?)\s*[-–—]\s*(\d+(?:\.\d+)?)$")
SINGLE_NUMBER_RE = re.compile(r"^(\d+(?:\.\d+)?)$")
_NON_ALNUM_RE = re.compile(r"[^a-z0-9\s]+")
_WHITESPACE_RE = re.compile(r"\s+")


def normalize_text(value: str | None) -> str:
    """Normalize names and titles for deterministic matching and dedup keys."""
    if not value:
        return ""
    text = unicodedata.normalize("NFKD", value)
    text = "".join(ch for ch in text if not unicodedata.combining(ch))
    text = text.lower().replace("&", " and ")
    text = _NON_ALNUM_RE.sub(" ", text)
    return _WHITESPACE_RE.sub(" ", text).strip()


def author_key(name: str | None) -> str:
    """An author's name for comparison, spaces and dots aside: "J.R.R. Tolkien", "J. R. R. Tolkien"
    and "JRR Tolkien" are one name."""
    return normalize_text(name).replace(" ", "")


def parse_sequence(sequence: str | None) -> tuple[float | None, bool, float | None, float | None]:
    """Parse ABS/catalog sequence strings into (sequence_num, is_omnibus, start, end)."""
    if not sequence:
        return None, False, None, None
    cleaned = sequence.strip()
    if not cleaned:
        return None, False, None, None

    omnibus_match = OMNIBUS_RANGE_RE.match(cleaned)
    if omnibus_match:
        start = float(omnibus_match.group(1))
        end = float(omnibus_match.group(2))
        if end >= start:
            return start, True, start, end

    single_match = SINGLE_NUMBER_RE.match(cleaned)
    if single_match:
        return float(single_match.group(1)), False, None, None

    return None, False, None, None
