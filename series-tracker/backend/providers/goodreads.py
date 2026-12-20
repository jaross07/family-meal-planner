"""Read a Goodreads book page for its title, author and ISBN (Goodreads has had no API since 2020).

Only used when someone pastes a Goodreads link to track a book. Best effort: the page's JSON-LD
block is read first, then its og:title; if Goodreads refuses the request (it blocks some automated
clients) the caller falls back to the title in the link itself.
"""

from __future__ import annotations

import html
import json
import re
from dataclasses import dataclass

from backend.providers.base import BaseProvider, TokenBucket

MAX_PAGE_BYTES = 2_000_000
_LD_RE = re.compile(r'<script[^>]+type="application/ld\+json"[^>]*>(.*?)</script>', re.S | re.I)
# Goodreads appends the series to a book's name: "Overworld (Overworld, #1)".
_SERIES_SUFFIX_RE = re.compile(r"\s*\([^()]*#\s*[\d.]+(?:-[\d.]+)?\)\s*$")
_OG_TITLE_RE = re.compile(r'<meta[^>]+property="og:title"[^>]+content="([^"]*)"', re.I)


@dataclass
class GoodreadsBook:
    title: str
    authors: list[str]
    isbn: str | None = None


def _title(raw: str) -> str:
    return _SERIES_SUFFIX_RE.sub("", html.unescape(raw)).strip()


def parse_page(page: str) -> GoodreadsBook | None:
    for block in _LD_RE.findall(page):
        try:
            data = json.loads(html.unescape(block.strip()))
        except ValueError:
            continue
        for item in data if isinstance(data, list) else [data]:
            if not isinstance(item, dict) or item.get("@type") != "Book" or not item.get("name"):
                continue
            raw_authors = item.get("author") or []
            raw_authors = raw_authors if isinstance(raw_authors, list) else [raw_authors]
            authors = [a["name"].strip() for a in raw_authors if isinstance(a, dict) and a.get("name")]
            isbn = str(item.get("isbn") or "").strip() or None
            return GoodreadsBook(_title(str(item["name"])), authors, isbn)
    match = _OG_TITLE_RE.search(page)
    if match and match.group(1).strip():
        return GoodreadsBook(_title(match.group(1)), [])
    return None


class GoodreadsProvider(BaseProvider):
    name = "goodreads"
    ALLOWED_HOSTS = ("www.goodreads.com", "goodreads.com")

    def __init__(self, transport=None, **kwargs) -> None:  # type: ignore[no-untyped-def]
        kwargs.setdefault("rate_limiter", TokenBucket(rate=10, per=60, capacity=2))
        kwargs.setdefault("max_retries", 1)
        super().__init__(transport, **kwargs)

    async def get_book(self, book_id: str) -> GoodreadsBook | None:
        resp = await self.request("GET", f"https://www.goodreads.com/book/show/{book_id}",
                                  headers={"Accept": "text/html"}, allow_404=True)
        if resp.status_code == 404:
            return None
        return parse_page(resp.text[:MAX_PAGE_BYTES])
