"""MyAnonamouse client: the site's Torrent Search (JSON) endpoint and nothing else.

The site lists the few endpoints that automation may use; using any other can cost Justin the
account, so :data:`SEARCH_URL` is the only address this client can call. It never downloads a
torrent. Requests are never retried here: backend/mam.py paces them and pauses after an error.

Written from the site's own page for the endpoint (Justin's copy, December 27, 2026).

Sign-in is a ``mam_id`` session cookie made for this service alone (Preferences > Security on the
site) and tied to the VM's IP. The site can hand back a replacement cookie with any answer; it is
kept in :attr:`rotated` for the caller to save.
"""

from __future__ import annotations

import html
import json
import re
from dataclasses import dataclass, field
from typing import Any

import httpx

from backend.providers.base import BaseProvider, ProviderError, SchemaError

SITE = "https://www.myanonamouse.net"
SEARCH_URL = f"{SITE}/tor/js/loadSearchJSONbasic.php"
AUDIOBOOKS = 13  # tor[main_cat]
PAGE_SIZE = 100

_SIZE = re.compile(r"^\s*([\d.,]+)\s*([KMGT]?)i?B?\s*$", re.IGNORECASE)
_UNITS = {"": 1, "K": 1024, "M": 1024**2, "G": 1024**3, "T": 1024**4}


class MamAuthError(ProviderError):
    """The site refused the session: a wrong or expired cookie, or one tied to another IP."""


@dataclass
class MamTorrent:
    id: str
    title: str
    authors: list[str] = field(default_factory=list)
    narrators: list[str] = field(default_factory=list)
    series: list[tuple[str, str]] = field(default_factory=list)  # (name, position as written)
    filetype: str = ""
    tags: str = ""
    language: str = ""  # "ENG"
    size_bytes: int | None = None
    added: str | None = None  # UTC, "YYYY-MM-DD HH:MM:SS"
    completed: int | None = None

    @property
    def url(self) -> str:
        return f"{SITE}/t/{self.id}"


@dataclass
class MamPage:
    torrents: list[MamTorrent]
    returned: int  # rows in the answer, before unusable ones are dropped
    total: int | None
    ids: list[str] = field(default_factory=list)  # every row's id, usable or not


def _text(value: Any) -> str:
    # A title such as "1984" arrives as a JSON number.
    return html.unescape(str(value)).strip() if value is not None else ""


def _int(value: Any) -> int | None:
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def _embedded(value: Any) -> list[Any]:
    """The values of ``author_info`` and friends: a JSON object, usually sent as a string."""
    if isinstance(value, str):
        if not value.strip():
            return []
        try:
            value = json.loads(value)
        except ValueError:
            return []
    if isinstance(value, dict):
        return list(value.values())
    return []


def parse_size(value: Any) -> int | None:
    """"1.2 GiB" or a plain number of bytes."""
    match = _SIZE.match(str(value)) if value is not None else None
    if not match:
        return None
    try:
        return int(float(match.group(1).replace(",", "")) * _UNITS[match.group(2).upper()])
    except ValueError:
        return None


def parse_torrent(row: Any) -> MamTorrent | None:
    if not isinstance(row, dict):
        return None
    tor_id, title = _int(row.get("id")), _text(row.get("title") or row.get("name"))
    if tor_id is None or not title:
        return None
    main_cat = _int(row.get("main_cat"))
    if main_cat is not None and main_cat != AUDIOBOOKS:
        return None
    series: list[tuple[str, str]] = []
    for entry in _embedded(row.get("series_info")):
        if isinstance(entry, list) and entry:
            series.append((_text(entry[0]), _text(entry[1]) if len(entry) > 1 else ""))
        elif isinstance(entry, str):
            series.append((_text(entry), ""))
    return MamTorrent(
        id=str(tor_id), title=title,
        authors=[_text(a) for a in _embedded(row.get("author_info")) if a],
        narrators=[_text(n) for n in _embedded(row.get("narrator_info")) if n],
        series=series,
        filetype=_text(row.get("filetype") or row.get("filetypes")), tags=_text(row.get("tags")),
        language=_text(row.get("lang_code")).upper(),
        size_bytes=parse_size(row.get("size")),
        added=_text(row.get("added")) or None,
        completed=_int(row.get("times_completed")),
    )


class MamProvider(BaseProvider):
    name = "myanonamouse"
    ALLOWED_HOSTS = ("www.myanonamouse.net",)
    timeout_seconds = 30.0

    def __init__(self, mam_id: str, transport: httpx.AsyncBaseTransport | None = None, **kwargs: Any) -> None:
        kwargs["max_retries"] = 0
        super().__init__(transport, **kwargs)
        self.mam_id = mam_id
        self.rotated: str | None = None

    def _build_client(self) -> httpx.AsyncClient:
        client = super()._build_client()
        client.follow_redirects = False  # a redirect means "sign in", and the cookie must not travel
        client.event_hooks = {"response": [self._read_cookie]}  # error answers too, before they raise
        return client

    async def _read_cookie(self, resp: httpx.Response) -> None:
        """Note a replacement cookie. Read by hand: the site may set mam_id twice for different paths,
        which ``cookies.get`` refuses."""
        fresh = next((c.value for c in reversed(list(resp.cookies.jar)) if c.name == "mam_id"
                      and c.value and c.value != "deleted"), None)
        if fresh and fresh != self.mam_id:
            self.rotated = fresh

    async def search(self, text: str = "", *, start_date: str = "", end_date: str = "", newest_first: bool = False,
                     offset: int = 0, page_size: int = PAGE_SIZE) -> MamPage:
        """One page of audiobook torrents that have a seeder. One request."""
        if not self.mam_id:
            raise MamAuthError(self.name, "MAM_ID is not set")
        body = {
            "tor": {
                "text": text,
                "srchIn": ["title", "author", "narrator", "series"],
                "searchType": "active",
                "searchIn": "torrents",
                "main_cat": [str(AUDIOBOOKS)],
                "browseFlagsHideVsShow": "0",
                "startDate": start_date,
                "endDate": end_date,
                "hash": "",
                "sortType": "dateDesc" if newest_first else "default",
                "startNumber": str(offset),
            },
            "perpage": page_size,  # beside "tor", not in it: there it is ignored and a page is 20
        }
        try:
            resp = await self.request("POST", SEARCH_URL, json=body, headers={"Cookie": f"mam_id={self.rotated or self.mam_id}"})
        except ProviderError as exc:
            if exc.http_status in (401, 403):
                raise MamAuthError(self.name, "the site refused the session (expired, or made for another IP)",
                                   exc.http_status) from exc
            raise
        except Exception as exc:  # a corrupt body, a cookie that can't be sent...: never the value itself
            raise ProviderError(self.name, f"the request failed ({type(exc).__name__})") from None
        finally:
            self.client.cookies.clear()  # the cookie is always sent by hand, once
        if resp.status_code >= 300 or "text/html" in resp.headers.get("Content-Type", "") and not resp.text.lstrip().startswith("{"):
            raise MamAuthError(self.name, "the site answered with a page instead of results; the session is not signed in",
                               resp.status_code)
        payload = self.parse_json(resp)
        if not isinstance(payload, dict):
            raise SchemaError(self.name, f"search returned {type(payload).__name__}, expected object")
        error = payload.get("error")
        if error:
            if "nothing returned" in str(error).lower():
                return MamPage([], 0, 0)
            raise ProviderError(self.name, f"search error: {str(error)[:200]}", http_status=resp.status_code)
        rows = payload.get("data")
        if not isinstance(rows, list):
            raise SchemaError(self.name, "missing field 'data'", http_status=resp.status_code)
        torrents = [t for t in map(parse_torrent, rows) if t is not None]
        if rows and not torrents and not any(isinstance(r, dict) and r.get("id") and r.get("title") is not None for r in rows):
            raise SchemaError(self.name, "no usable torrent in the answer", http_status=resp.status_code)
        # Not "total": that is only what the server has loaded so far, and grows with later pages.
        total = _int(payload.get("total_found"))
        return MamPage(torrents, len(rows), total if total is not None else _int(payload.get("found")),
                       [str(r["id"]) for r in rows if isinstance(r, dict) and r.get("id")])
