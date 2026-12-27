"""Entra ID access-token validation (IDN-001, IDN-002, IDN-004, IDN-005).

Ported from MCP Gateway ``src/mcpgw/identity/tokens.py`` (ADR 0016 there):

* **agent**: client-credentials (app-only) token, no ``scp``. The calling application
  (``azp``, or ``appid`` on v1-shaped claims) must be a registered caller.
* **user**: delegated token whose ``scp`` carries the gateway's user scope, issued to a
  registered host application (``user_client_ids``).
* **agent_for_user**: such a token issued to a registered caller that acts for users
  (``on_behalf_of``, ADR 0015). Policy checks both the caller and the user. Such a caller is
  refused without a user, so a delegated call never turns into the caller's own.

The raw token is not part of the principal: it is not logged, audited or returned (IDN-004).
"""

from __future__ import annotations

import json
import logging
import time
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any, cast

import anyio
import httpx
import jwt
from jwt import PyJWK

from a2agw.identity.principal import Principal, PrincipalKind

log = logging.getLogger(__name__)

JwksFetcher = Callable[[], Awaitable[dict[str, Any]]]
"""Returns a JWKS document ({"keys": [...]})."""

ALLOWED_ALGORITHMS = ("RS256",)


def http_jwks_fetcher(url: str, timeout: float = 10.0) -> JwksFetcher:
    async def fetch() -> dict[str, Any]:
        async with httpx.AsyncClient(timeout=timeout) as client:
            resp = await client.get(url)
            resp.raise_for_status()
            return cast(dict[str, Any], resp.json())

    return fetch


def file_jwks_fetcher(path: Path) -> JwksFetcher:
    """Local development issuer (IDN-005): JWKS written by ``scripts/dev_token.py``."""

    async def fetch() -> dict[str, Any]:
        return cast(dict[str, Any], json.loads(await anyio.Path(path).read_text(encoding="utf-8")))

    return fetch


class JwksCache:
    """Caches signing keys; refetches at most once per ``min_refetch_seconds`` on unknown kid."""

    def __init__(
        self, fetch: JwksFetcher, ttl_seconds: int = 3600, min_refetch_seconds: int = 60
    ) -> None:
        self._fetch = fetch
        self._ttl = ttl_seconds
        self._min_refetch = min_refetch_seconds
        self._keys: dict[str, PyJWK] = {}
        self._fetched_at = 0.0
        self._lock = anyio.Lock()

    async def _refresh(self) -> None:
        doc = await self._fetch()
        keys: dict[str, PyJWK] = {}
        for jwk in cast(list[dict[str, Any]], doc.get("keys", [])):
            kid = jwk.get("kid")
            if not kid or jwk.get("kty") != "RSA":
                continue
            try:
                keys[str(kid)] = PyJWK.from_dict(jwk)
            except jwt.PyJWTError:
                continue
        self._keys = keys
        self._fetched_at = time.monotonic()

    async def get(self, kid: str) -> PyJWK | None:
        async with self._lock:
            age = time.monotonic() - self._fetched_at
            if (
                not self._keys
                or age > self._ttl
                or (kid not in self._keys and age > self._min_refetch)
            ):
                await self._refresh()
            return self._keys.get(kid)


@dataclass(frozen=True, slots=True)
class AuthFailure:
    """Why a token was rejected; safe to audit (contains no token material)."""

    code: str
    client_id: str | None = None


class AuthError(Exception):
    def __init__(self, failure: AuthFailure) -> None:
        super().__init__(failure.code)
        self.failure = failure


class EntraTokenVerifier:
    def __init__(
        self,
        *,
        jwks: JwksCache,
        issuer: str,
        audiences: list[str],
        callers: Callable[[], Mapping[str, str]],
        user_client_ids: list[str] | None = None,
        user_scope: str = "A2A.Access",
        leeway_seconds: int = 60,
        delegated_callers: Callable[[], frozenset[str]] = frozenset[str],
    ) -> None:
        """``callers`` returns the registered callers as ``{client_id: caller name}``;
        ``delegated_callers`` the names of those that act for users, and only for users."""
        if not audiences:
            raise ValueError("at least one accepted audience is required")
        self._jwks = jwks
        self._issuer = issuer
        self._audiences = audiences
        self._callers = callers
        self._delegated = delegated_callers
        self._user_clients = frozenset(user_client_ids or ())
        self._user_scope = user_scope
        self._leeway = leeway_seconds

    async def verify(self, token: str) -> Principal:
        """Return the principal or raise ``AuthError``."""
        try:
            header = jwt.get_unverified_header(token)
        except jwt.PyJWTError:
            raise AuthError(AuthFailure("malformed_token")) from None
        if header.get("alg") not in ALLOWED_ALGORITHMS:
            raise AuthError(AuthFailure("unsupported_alg"))
        kid = header.get("kid")
        if not isinstance(kid, str):
            raise AuthError(AuthFailure("missing_kid"))
        try:
            key = await self._jwks.get(kid)
        except Exception:
            log.exception("JWKS fetch failed")
            raise AuthError(AuthFailure("jwks_unavailable")) from None
        if key is None:
            raise AuthError(AuthFailure("unknown_signing_key"))

        try:
            claims: dict[str, Any] = jwt.decode(
                token,
                key=key,
                algorithms=list(ALLOWED_ALGORITHMS),
                audience=self._audiences,
                issuer=self._issuer,
                leeway=self._leeway,
                options={"require": ["exp", "iat", "iss", "aud"]},
            )
        except jwt.ExpiredSignatureError:
            raise AuthError(AuthFailure("token_expired")) from None
        except jwt.ImmatureSignatureError:
            raise AuthError(AuthFailure("token_not_yet_valid")) from None
        except jwt.InvalidAudienceError:
            raise AuthError(AuthFailure("wrong_audience")) from None
        except jwt.InvalidIssuerError:
            raise AuthError(AuthFailure("wrong_issuer")) from None
        except jwt.PyJWTError:
            raise AuthError(AuthFailure("invalid_token")) from None

        client_id = claims.get("azp") or claims.get("appid")
        if not isinstance(client_id, str) or not client_id:
            raise AuthError(AuthFailure("missing_client_id"))

        kind: PrincipalKind
        caller: str | None = None
        user_id: str | None = None
        scp = claims.get("scp")
        if scp is None:
            caller = self._callers().get(client_id)
            if caller is None:
                raise AuthError(AuthFailure("unknown_caller", client_id))
            if caller in self._delegated():
                raise AuthError(AuthFailure("user_required", client_id))
            kind = "agent"
        else:
            scopes = scp.split() if isinstance(scp, str) else []
            if self._user_scope not in scopes:
                raise AuthError(AuthFailure("missing_user_scope", client_id))
            oid = claims.get("oid")
            if not isinstance(oid, str) or not oid:
                raise AuthError(AuthFailure("missing_user", client_id))
            caller = self._callers().get(client_id)
            if caller is not None:
                if caller not in self._delegated():
                    raise AuthError(AuthFailure("caller_not_delegated", client_id))
                kind = "agent_for_user"
            elif client_id in self._user_clients:
                kind = "user"
            else:
                raise AuthError(AuthFailure("unknown_client", client_id))
            user_id = oid

        roles_claim = claims.get("roles", [])
        roles: frozenset[str] = frozenset()
        if isinstance(roles_claim, list):
            roles = frozenset(r for r in cast(list[object], roles_claim) if isinstance(r, str))
        tid = claims.get("tid")
        tenant = tid if isinstance(tid, str) and tid else None
        if kind == "agent_for_user" and tenant is None:
            raise AuthError(AuthFailure("missing_tenant", client_id))
        return Principal(
            kind=kind,
            client_id=client_id,
            caller=caller,
            user_id=user_id,
            roles=roles,
            tenant_id=tenant,
            expires_at=float(claims["exp"]),
        )
