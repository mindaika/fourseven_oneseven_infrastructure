"""Auth0 RS256 bearer-token verification.

Copied from ha_export/api/auth.py (homelab-api); keep the two in step.

Follows the pattern already used by dancetrak/jobify/pixify so there is one
auth story across the site, with two deliberate differences:

* JWKS is CACHED. The existing apps fetch Auth0's key set on every request,
  which adds a round trip to each call and makes every endpoint unavailable
  whenever Auth0 is unreachable. Keys rotate rarely; a TTL cache with a forced
  refresh on unknown `kid` keeps rotation working without the per-request cost.
  Forced refreshes are rate-limited: the `kid` comes from an UNVERIFIED
  header, so without a cooldown anyone could send made-up key ids and make
  every request wait on Auth0.
  Failed fetches back off too: during an Auth0 outage at most one request per
  backoff window waits on the timeout. The rest use the last good key set if
  there is one (stale keys still verify tokens signed with them), or get a
  503 immediately.

* No query-parameter token fallback. That exists in dancetrak so `<video>` and
  `<img>` elements can authenticate, which this JSON API never needs -- and
  tokens in query strings land in access logs and browser history.
"""
from __future__ import annotations

import json
import time
from functools import wraps
from os import environ
from typing import Any, Callable
from urllib.request import urlopen

from flask import request
from jose import jwt

JWKS_TTL_SECONDS = 3600
# Minimum gap between refreshes forced by an unknown kid. Auth0 publishes a
# new key before signing with it, so a real rotation is picked up by the
# first unknown-kid request after the cooldown (or by the hourly TTL).
JWKS_FORCED_REFRESH_COOLDOWN_SECONDS = 300
JWKS_FETCH_TIMEOUT_SECONDS = 5
JWKS_FAILURE_BACKOFF_SECONDS = 30
_jwks_cache: dict[str, Any] = {
    "fetched_at": 0.0, "keys": None, "forced_at": 0.0, "failed_at": 0.0}


class AuthError(Exception):
    def __init__(self, error: str, status_code: int):
        self.error = error
        self.status_code = status_code


def _fetch_jwks(force: bool = False) -> dict:
    now = time.time()
    cached = _jwks_cache["keys"]
    if (not force and cached is not None
            and now - _jwks_cache["fetched_at"] < JWKS_TTL_SECONDS):
        return cached
    if now - _jwks_cache["failed_at"] < JWKS_FAILURE_BACKOFF_SECONDS:
        return _stale_or_unavailable(cached)
    domain = environ["AUTH0_DOMAIN"]
    try:
        with urlopen(f"https://{domain}/.well-known/jwks.json",
                     timeout=JWKS_FETCH_TIMEOUT_SECONDS) as r:
            keys = json.loads(r.read())
    except Exception:                    # noqa: BLE001 -- any failure backs off
        _jwks_cache["failed_at"] = now
        return _stale_or_unavailable(cached)
    _jwks_cache.update(fetched_at=now, keys=keys, failed_at=0.0)
    return keys


def _stale_or_unavailable(cached: dict | None) -> dict:
    if cached is not None:
        return cached
    raise AuthError("Identity provider unreachable; try again shortly", 503)


def _find_key(jwks: dict, kid: str) -> dict | None:
    for key in jwks.get("keys", []):
        if key.get("kid") == kid:
            return {k: key[k] for k in ("kty", "kid", "use", "n", "e")}
    return None


def _rsa_key_for(kid: str) -> dict:
    if not kid:
        raise AuthError("Token header has no key id", 401)
    key = _find_key(_fetch_jwks(), kid)
    if key is not None:
        return key
    # Unknown kid: maybe a rotation, maybe a forged token. Refresh at most once
    # per cooldown; otherwise reject from the cache without calling Auth0.
    now = time.time()
    if now - _jwks_cache["forced_at"] >= JWKS_FORCED_REFRESH_COOLDOWN_SECONDS:
        _jwks_cache["forced_at"] = now
        key = _find_key(_fetch_jwks(force=True), kid)
        if key is not None:
            return key
    raise AuthError("Unable to find appropriate signing key", 401)


def get_token() -> str:
    auth = request.headers.get("Authorization")
    if not auth:
        raise AuthError("Authorization header is missing", 401)
    parts = auth.split()
    if len(parts) != 2 or parts[0].lower() != "bearer":
        raise AuthError("Authorization header must be 'Bearer <token>'", 401)
    return parts[1]


def requires_auth(f: Callable) -> Callable:
    @wraps(f)
    def decorated(*args: Any, **kwargs: Any) -> Any:
        token = get_token()
        try:
            header = jwt.get_unverified_header(token)
        except jwt.JWTError:
            raise AuthError("Invalid header; token malformed", 401)

        try:
            payload = jwt.decode(
                token,
                _rsa_key_for(header.get("kid", "")),
                algorithms=["RS256"],
                audience=environ["AUTH0_AUDIENCE"],
                issuer=f"https://{environ['AUTH0_DOMAIN']}/")
        except jwt.ExpiredSignatureError:
            raise AuthError("Token is expired", 401)
        except jwt.JWTClaimsError:
            raise AuthError("Invalid claims (audience or issuer)", 401)
        except AuthError:
            raise
        except Exception as exc:         # noqa: BLE001
            raise AuthError(f"Unable to verify token: {type(exc).__name__}", 401)

        return f(*args, current_user=payload.get("sub"), **kwargs)

    return decorated
