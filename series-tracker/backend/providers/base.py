"""Shared plumbing for upstream metadata provider clients.

Every provider client in this package:

* accepts an optional ``httpx.AsyncBaseTransport`` so tests can inject ``httpx.MockTransport``;
* only talks to hosts on its own allowlist (``ALLOWED_HOSTS``);
* retries 429 / 5xx responses with exponential backoff, honouring ``Retry-After``;
* raises :class:`SchemaError` when a response does not have the structure we rely on, so the
  health layer can mark the provider ``broken`` with ``schema_valid = 0``.
"""

from __future__ import annotations

import asyncio
import logging
import time
from collections.abc import Awaitable, Callable, Iterable, Mapping
from dataclasses import dataclass, field
from typing import Any
from urllib.parse import urlsplit

import httpx

logger = logging.getLogger(__name__)

DEFAULT_TIMEOUT_SECONDS = 15.0
DEFAULT_MAX_RETRIES = 3
DEFAULT_BACKOFF_BASE_SECONDS = 1.0
MAX_RETRY_AFTER_SECONDS = 60.0
RETRYABLE_STATUS = frozenset({429, 500, 502, 503, 504})

USER_AGENT = "series-tracker/0.2 (+self-hosted audiobook series tracker)"

SleepFn = Callable[[float], Awaitable[None]]


class ProviderError(RuntimeError):
    """A provider request failed (network error, non-2xx after retries, disallowed host)."""

    def __init__(self, provider: str, message: str, http_status: int | None = None) -> None:
        super().__init__(f"{provider}: {message}")
        self.provider = provider
        self.http_status = http_status


class SchemaError(ProviderError):
    """A provider answered, but the payload no longer matches the structure we parse."""


class CircuitOpenError(ProviderError):
    """The provider's circuit breaker is open for the current pass."""


@dataclass
class HealthResult:
    """Outcome of a single provider health probe, written to ``provider_health``."""

    provider_name: str
    status: str  # healthy | degraded | broken
    http_status: int | None = None
    schema_valid: bool = True
    error_message: str | None = None
    latency_ms: float | None = None
    details: dict[str, Any] = field(default_factory=dict)

    @property
    def is_healthy(self) -> bool:
        return self.status == "healthy"


class TokenBucket:
    """Async token bucket. ``rate`` tokens are refilled per ``per`` seconds, up to ``capacity``."""

    def __init__(
        self,
        rate: float,
        per: float = 60.0,
        capacity: float | None = None,
        clock: Callable[[], float] = time.monotonic,
        sleep: SleepFn = asyncio.sleep,
    ) -> None:
        if rate <= 0 or per <= 0:
            raise ValueError("rate and per must be positive")
        self.rate = float(rate)
        self.per = float(per)
        self.capacity = float(capacity if capacity is not None else rate)
        self._tokens = self.capacity
        self._clock = clock
        self._sleep = sleep
        self._updated = clock()
        self._lock = asyncio.Lock()

    def _refill(self) -> None:
        now = self._clock()
        elapsed = max(0.0, now - self._updated)
        self._updated = now
        self._tokens = min(self.capacity, self._tokens + elapsed * self.rate / self.per)

    async def acquire(self, tokens: float = 1.0) -> float:
        """Wait until ``tokens`` are available, then take them. Returns seconds waited."""
        waited = 0.0
        async with self._lock:
            while True:
                self._refill()
                if self._tokens >= tokens:
                    self._tokens -= tokens
                    return waited
                deficit = tokens - self._tokens
                delay = deficit * self.per / self.rate
                waited += delay
                await self._sleep(delay)


class CircuitBreaker:
    """Per-pass breaker: after ``threshold`` errors the circuit opens until :meth:`reset`."""

    def __init__(self, threshold: int = 3) -> None:
        self.threshold = threshold
        self.failures = 0

    @property
    def is_open(self) -> bool:
        return self.failures >= self.threshold

    def record_success(self) -> None:
        # Successes do not close the circuit mid-pass; the plan counts errors per pass.
        return None

    def record_failure(self) -> None:
        self.failures += 1

    def reset(self) -> None:
        self.failures = 0


def host_allowed(url: str, allowed_hosts: Iterable[str]) -> bool:
    host = (urlsplit(url).hostname or "").lower()
    return any(host == h or host.endswith("." + h) for h in allowed_hosts)


def _retry_after_seconds(resp: httpx.Response) -> float | None:
    raw = resp.headers.get("Retry-After")
    if not raw:
        return None
    try:
        return min(MAX_RETRY_AFTER_SECONDS, max(0.0, float(raw)))
    except ValueError:
        return None


class BaseProvider:
    """Base class holding the HTTP client, allowlist, retry and rate-limit behaviour."""

    name: str = "base"
    ALLOWED_HOSTS: tuple[str, ...] = ()
    timeout_seconds: float = DEFAULT_TIMEOUT_SECONDS

    def __init__(
        self,
        transport: httpx.AsyncBaseTransport | None = None,
        *,
        max_retries: int = DEFAULT_MAX_RETRIES,
        backoff_base: float = DEFAULT_BACKOFF_BASE_SECONDS,
        rate_limiter: TokenBucket | None = None,
        sleep: SleepFn = asyncio.sleep,
        timeout: float | None = None,
    ) -> None:
        self._transport = transport
        self.max_retries = max_retries
        self.backoff_base = backoff_base
        self.rate_limiter = rate_limiter
        self._sleep = sleep
        if timeout is not None:
            self.timeout_seconds = timeout
        self._client: httpx.AsyncClient | None = None
        self.retries_performed = 0

    # -- lifecycle ---------------------------------------------------------------------------

    def _build_client(self) -> httpx.AsyncClient:
        kwargs: dict[str, Any] = {
            "timeout": self.timeout_seconds,
            "headers": {"User-Agent": USER_AGENT, "Accept": "application/json"},
            "follow_redirects": True,
        }
        if self._transport is not None:
            kwargs["transport"] = self._transport
        return httpx.AsyncClient(**kwargs)

    @property
    def client(self) -> httpx.AsyncClient:
        if self._client is None:
            self._client = self._build_client()
        return self._client

    async def aclose(self) -> None:
        if self._client is not None:
            await self._client.aclose()
            self._client = None

    async def __aenter__(self) -> "BaseProvider":
        return self

    async def __aexit__(self, *exc: object) -> None:
        await self.aclose()

    # -- requests ----------------------------------------------------------------------------

    async def request(
        self,
        method: str,
        url: str,
        *,
        params: Mapping[str, Any] | None = None,
        json: Any = None,
        headers: Mapping[str, str] | None = None,
        allow_404: bool = False,
    ) -> httpx.Response:
        """Send a request with allowlist, rate-limit and retry handling.

        With ``allow_404`` a 404 response is returned to the caller instead of raised.
        """
        if not host_allowed(url, self.ALLOWED_HOSTS):
            raise ProviderError(self.name, f"host not in allowlist: {urlsplit(url).hostname}")

        attempt = 0
        while True:
            if self.rate_limiter is not None:
                await self.rate_limiter.acquire()
            try:
                resp = await self.client.request(method, url, params=params, json=json, headers=headers)
            except httpx.TimeoutException as exc:
                if attempt < self.max_retries:
                    await self._backoff(attempt, None)
                    attempt += 1
                    continue
                raise ProviderError(self.name, f"timeout: {exc!r}") from exc
            except httpx.TransportError as exc:
                if attempt < self.max_retries:
                    await self._backoff(attempt, None)
                    attempt += 1
                    continue
                raise ProviderError(self.name, f"transport error: {exc!r}") from exc

            if resp.status_code in RETRYABLE_STATUS and attempt < self.max_retries:
                await self._backoff(attempt, _retry_after_seconds(resp))
                attempt += 1
                continue
            if resp.status_code == 404 and allow_404:
                return resp
            if resp.status_code >= 400:
                snippet = " ".join(resp.text[:200].split()) if resp.content else ""
                raise ProviderError(
                    self.name,
                    f"HTTP {resp.status_code} for {method} {urlsplit(url).path}"
                    + (f": {snippet}" if snippet else ""),
                    http_status=resp.status_code,
                )
            return resp

    async def _backoff(self, attempt: int, retry_after: float | None) -> None:
        delay = retry_after if retry_after is not None else self.backoff_base * (2**attempt)
        self.retries_performed += 1
        logger.info("%s: retrying in %.1fs (attempt %d)", self.name, delay, attempt + 1)
        await self._sleep(delay)

    async def get_json(self, url: str, **kwargs: Any) -> Any:
        resp = await self.request("GET", url, **kwargs)
        return self.parse_json(resp)

    def parse_json(self, resp: httpx.Response) -> Any:
        try:
            return resp.json()
        except ValueError as exc:
            raise SchemaError(self.name, "response is not valid JSON", http_status=resp.status_code) from exc

    # -- health ------------------------------------------------------------------------------

    async def health_check(self) -> HealthResult:  # pragma: no cover - overridden
        raise NotImplementedError

    async def _timed_probe(self, probe: Callable[[], Awaitable[dict[str, Any] | None]]) -> HealthResult:
        """Run ``probe`` and convert its outcome to a :class:`HealthResult`.

        * success, including success after retries -> healthy (retry count noted)
        * SchemaError -> broken, schema_valid False
        * 429 / 5xx / timeout -> degraded (provider up but struggling)
        * other errors (401/403/404, disallowed host) -> broken
        """
        self.retries_performed = 0
        started = time.perf_counter()
        try:
            details = await probe() or {}
        except SchemaError as exc:
            return HealthResult(
                self.name, "broken", exc.http_status, False, str(exc), _ms(started)
            )
        except ProviderError as exc:
            status = "degraded" if exc.http_status in RETRYABLE_STATUS or exc.http_status is None else "broken"
            if exc.http_status is None and "allowlist" in str(exc):
                status = "broken"
            return HealthResult(self.name, status, exc.http_status, True, str(exc), _ms(started))
        latency = _ms(started)
        # A probe that recovered through retries is healthy: alerting on a transient 429 that
        # already cleared would be noise. The retry count stays visible as a note.
        message = f"succeeded after {self.retries_performed} retries" if self.retries_performed else None
        if self.retries_performed:
            details = {**details, "retries": self.retries_performed}
        return HealthResult(self.name, "healthy", 200, True, message, latency, details)


def _ms(started: float) -> float:
    return round((time.perf_counter() - started) * 1000, 1)


# -- schema assertions --------------------------------------------------------------------------


def require(provider: str, payload: Any, path: str, expected: type | tuple[type, ...]) -> Any:
    """Walk ``path`` (dot-separated, ``[0]`` for list index) and assert the leaf's type.

    Raises :class:`SchemaError` naming the first missing or mistyped segment.
    """
    current = payload
    walked: list[str] = []
    for segment in path.split("."):
        if not segment:
            continue
        key, _, index = segment.partition("[")
        if key:
            walked.append(key)
            if not isinstance(current, Mapping) or key not in current:
                raise SchemaError(provider, f"missing field '{'.'.join(walked)}'")
            current = current[key]
        if index:
            idx = int(index.rstrip("]"))
            walked.append(f"[{idx}]")
            if not isinstance(current, list) or len(current) <= idx:
                raise SchemaError(provider, f"missing list element '{'.'.join(walked)}'")
            current = current[idx]
    if not isinstance(current, expected):
        names = expected.__name__ if isinstance(expected, type) else "/".join(t.__name__ for t in expected)
        raise SchemaError(provider, f"field '{path}' is {type(current).__name__}, expected {names}")
    return current
