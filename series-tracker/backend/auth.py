"""Who is making a change: the signed-in Audiobookshelf user, a Cloudflare Access JWT (people, when
sign-in is turned off) or the M2M write secret (scripts).

With ``LOGIN_REQUIRED`` on (the default since Phase 1.5) a person is the ABS user signed in through
backend/login.py, and the audit actor is their ABS username. The Access JWT below is only used
when sign-in is turned off.

Reads are protected at the edge by the Zero Trust "Family access" policy. Mutations are also
checked here (PLAN_V3 Section 3):

* ``Cf-Access-Jwt-Assertion`` is verified against the team's signing keys
  (``{CF_ACCESS_TEAM_DOMAIN}/cdn-cgi/access/certs``), ``CF_ACCESS_AUD`` and the issuer. The
  ``email`` claim becomes the audit actor.
* ``X-Api-Write-Secret`` equal to ``API_WRITE_SECRET`` (constant-time compare) is accepted for
  machine-to-machine calls; the actor is ``m2m``.

With neither configured, every mutation is refused rather than silently allowed.
"""

from __future__ import annotations

import asyncio
import hmac
import logging
import time
from dataclasses import dataclass
from typing import Any

import httpx
import jwt
from fastapi import HTTPException, Request, status

from backend.config import Settings

logger = logging.getLogger(__name__)

JWKS_TTL_SECONDS = 3600
JWKS_MIN_REFETCH_SECONDS = 60  # an unknown key id refetches at most once a minute
WRITE_SECRET_HEADER = "X-Api-Write-Secret"
CF_JWT_HEADER = "Cf-Access-Jwt-Assertion"


@dataclass(frozen=True)
class Actor:
    name: str  # CF Access email or 'm2m'
    kind: str  # 'person' | 'm2m'


class JWKSCache:
    """Caches the Access signing keys; refetches on expiry, or on an unknown key id (key rotation)
    at most once a minute."""

    def __init__(self, transport: httpx.AsyncBaseTransport | None = None) -> None:
        self.transport = transport
        self._keys: dict[str, Any] = {}
        self._fetched_at = 0.0
        self._team = ""
        self._lock = asyncio.Lock()

    async def _refresh(self, team_domain: str) -> None:
        kwargs: dict[str, Any] = {"timeout": 10.0}
        if self.transport is not None:
            kwargs["transport"] = self.transport
        async with httpx.AsyncClient(**kwargs) as client:
            resp = await client.get(f"{team_domain}/cdn-cgi/access/certs")
            resp.raise_for_status()
            data = resp.json()
        keys: dict[str, Any] = {}
        for jwk in data.get("keys", []):
            kid = jwk.get("kid")
            if kid:
                keys[kid] = jwt.PyJWK.from_dict(jwk).key
        self._keys, self._fetched_at, self._team = keys, time.monotonic(), team_domain

    async def key_for(self, team_domain: str, kid: str) -> Any:
        async with self._lock:  # one fetch at a time; waiting requests reuse its result
            age = time.monotonic() - self._fetched_at
            stale = age > JWKS_TTL_SECONDS or self._team != team_domain
            # A made-up kid must not turn every request into a fetch from Cloudflare.
            unknown = kid not in self._keys and age > JWKS_MIN_REFETCH_SECONDS
            if stale or unknown:
                await self._refresh(team_domain)
        if kid not in self._keys:
            raise jwt.InvalidKeyError("unknown signing key")
        return self._keys[kid]


async def verify_access_jwt(token: str, cfg: Settings, cache: JWKSCache) -> str:
    """Return the verified email claim or raise ``jwt.PyJWTError``."""
    header = jwt.get_unverified_header(token)
    if header.get("alg") != "RS256":
        raise jwt.InvalidAlgorithmError("unexpected algorithm")
    key = await cache.key_for(cfg.CF_ACCESS_TEAM_DOMAIN, header.get("kid", ""))
    claims = jwt.decode(
        token,
        key=key,
        algorithms=["RS256"],
        audience=cfg.CF_ACCESS_AUD,
        issuer=cfg.CF_ACCESS_TEAM_DOMAIN,
        options={"require": ["exp", "iat", "aud", "iss"]},
    )
    email = claims.get("email")
    if not email:
        raise jwt.MissingRequiredClaimError("email")
    return str(email)


async def require_actor(request: Request) -> Actor:
    """FastAPI dependency for every mutating route."""
    cfg: Settings = request.app.state.settings
    # The Access JWT rides on the browser's cookie, so a page on another site could submit a form
    # here with it. Browsers mark such requests; only the tracker's own pages may make changes.
    if request.headers.get("sec-fetch-site") in ("cross-site", "same-site"):
        raise HTTPException(status.HTTP_403_FORBIDDEN, "changes must come from the tracker's own pages")
    # Signed in with an Audiobookshelf account (backend/login.py): the middleware already checked
    # the session. It wins over the write secret, which the local dev proxy adds to every request.
    user = getattr(request.state, "user", None)
    if user is not None:
        return Actor(user.username, "person")
    secret = request.headers.get(WRITE_SECRET_HEADER)
    if secret and cfg.API_WRITE_SECRET and hmac.compare_digest(secret.encode(), cfg.API_WRITE_SECRET.encode()):
        return Actor("m2m", "m2m")
    if cfg.LOGIN_REQUIRED:
        raise HTTPException(status.HTTP_401_UNAUTHORIZED, "sign_in_required")
    token = request.headers.get(CF_JWT_HEADER)
    if token and cfg.CF_ACCESS_AUD and cfg.CF_ACCESS_TEAM_DOMAIN:
        try:
            email = await verify_access_jwt(token, cfg, request.app.state.jwks)
        except (jwt.PyJWTError, httpx.HTTPError, ValueError) as exc:
            logger.info("rejected Access JWT: %s", type(exc).__name__)
            raise HTTPException(status.HTTP_403_FORBIDDEN, "invalid Cloudflare Access token") from exc
        return Actor(email, "person")
    if not (cfg.API_WRITE_SECRET or (cfg.CF_ACCESS_AUD and cfg.CF_ACCESS_TEAM_DOMAIN)):
        raise HTTPException(status.HTTP_503_SERVICE_UNAVAILABLE, "write access is not configured")
    raise HTTPException(status.HTTP_401_UNAUTHORIZED, "a Cloudflare Access token or write secret is required")
