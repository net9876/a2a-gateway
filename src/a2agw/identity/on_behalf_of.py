"""The signed-in user's identity on a call to an agent (ADR 0015).

For an agent whose credential is ``obo`` the gateway sends, per call:

- an Entra token for the user with the agent as audience and the gateway as actor,
  exchanged from the caller's delegated token (on-behalf-of flow). The caller's own token
  goes to Entra only, never to the agent (IDN-003);
- with a ``delegation`` block, ``A2A-Gateway-Delegation``: a short-lived Ed25519-signed JWT
  that states what this user, through this client and this agent, may use at the MCP
  gateway. It carries what the Entra token cannot: the origin and the inherited limits.

Never downgraded: without a user, or when an exchange fails, the call fails.
Exchange code ported from MCP Gateway ``credentials/obo.py`` (ADR 0018 there).
"""

from __future__ import annotations

import base64
import time
import uuid
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass, field
from typing import Any, Protocol, cast

import anyio
import httpx
import jwt
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from cryptography.hazmat.primitives.serialization import Encoding, PublicFormat

from a2agw.identity.principal import Principal
from a2agw.registry.manifests import AgentManifest, Registry

HEADER = "A2A-Gateway-Delegation"
ASSERTION_JWT_TYPE = "a2a-delegation+jwt"
ASSERTION_SECONDS = 600.0
MAX_CACHE_SECONDS = 3600.0
EXPIRY_MARGIN_SECONDS = 60.0
MAX_CACHED = 10_000
EXCHANGE_AUDIENCE = "api://AzureADTokenExchange/.default"
CLIENT_ASSERTION_TYPE = "urn:ietf:params:oauth:client-assertion-type:jwt-bearer"
GRANT_TYPE = "urn:ietf:params:oauth:grant-type:jwt-bearer"


class IdentityError(Exception):
    """The user's identity cannot be passed on. ``code`` is safe to audit."""

    def __init__(self, code: str) -> None:
        super().__init__(code)
        self.code = code


@dataclass(frozen=True, slots=True)
class Exchanged:
    token: str = field(repr=False)
    expires_at: float


class TokenExchanger(Protocol):
    async def exchange(self, assertion: str, scope: str) -> Exchanged: ...


class EntraOnBehalfOf:
    """Entra v2.0 token endpoint; the gateway proves itself with a managed identity token its
    app registration trusts, so there is no client secret."""

    def __init__(
        self,
        *,
        token_url: str,
        client_id: str,
        client_assertion: Callable[[], Awaitable[str]],
        audiences: Mapping[str, str] | None = None,
        transport: httpx.AsyncBaseTransport | None = None,
        clock: Callable[[], float] = time.time,
    ) -> None:
        self._url = token_url
        self._client_id = client_id
        self._client_assertion = client_assertion
        self._audiences = dict(audiences or {})
        self._clock = clock
        self._transport = transport

    def _registered(self, scope: str) -> str:
        """Manifests name an API; its application ID URI in this tenant is configuration."""
        api, _, name = scope.rpartition("/")
        return f"{self._audiences.get(api, api)}/{name}"

    async def exchange(self, assertion: str, scope: str) -> Exchanged:
        try:
            proof = await self._client_assertion()
        except Exception:
            raise IdentityError("gateway_credential_unavailable") from None
        try:
            async with httpx.AsyncClient(transport=self._transport, timeout=10.0) as http:
                response = await http.post(
                    self._url,
                    data={
                        "grant_type": GRANT_TYPE,
                        "client_id": self._client_id,
                        "client_assertion_type": CLIENT_ASSERTION_TYPE,
                        "client_assertion": proof,
                        "assertion": assertion,
                        "scope": self._registered(scope),
                        "requested_token_use": "on_behalf_of",
                    },
                )
            body = cast(dict[str, Any], response.json())
            error, token = body.get("error"), body.get("access_token")
            lifetime = body.get("expires_in")
        except (httpx.HTTPError, ValueError, AttributeError):
            raise IdentityError("identity_provider_unavailable") from None
        if response.status_code != 200:
            # Only the OAuth code: ``error_description`` can name users and tenants.
            known = {"invalid_grant", "interaction_required", "invalid_client", "invalid_scope"}
            raise IdentityError(error if error in known else "exchange_refused")
        if not isinstance(token, str) or not token or not isinstance(lifetime, int | float):
            raise IdentityError("exchange_refused")
        return Exchanged(token, self._clock() + float(lifetime))


def managed_identity_assertion(client_id: str | None) -> Callable[[], Awaitable[str]]:
    holder: list[Any] = []

    async def assertion() -> str:
        if not holder:
            from azure.identity import ManagedIdentityCredential

            holder.append(ManagedIdentityCredential(client_id=client_id))
        token = await anyio.to_thread.run_sync(holder[0].get_token, EXCHANGE_AUDIENCE)
        return str(token.token)

    return assertion


class DelegationSigner:
    """Signs ``A2A-Gateway-Delegation``. The MCP gateway holds only the public key."""

    def __init__(self, seed: str, *, key_id: str, issuer: str) -> None:
        raw = base64.urlsafe_b64decode(seed + "=" * (-len(seed) % 4))
        self._key = Ed25519PrivateKey.from_private_bytes(raw)
        self._key_id = key_id
        self._issuer = issuer

    def public_key(self) -> str:
        raw = self._key.public_key().public_bytes(Encoding.Raw, PublicFormat.Raw)
        return base64.urlsafe_b64encode(raw).rstrip(b"=").decode()

    @property
    def issuer(self) -> str:
        return self._issuer

    def sign(self, claims: dict[str, Any], *, typ: str = ASSERTION_JWT_TYPE) -> str:
        return jwt.encode(
            {"iss": self._issuer, "jti": uuid.uuid4().hex, **claims},
            self._key,
            algorithm="EdDSA",
            headers={"kid": self._key_id, "typ": typ},
        )

    def verify(self, value: str, *, typ: str, audience: str) -> dict[str, Any] | None:
        """Claims of a value this gateway signed, of this type and for this audience, unexpired;
        None for anything else."""
        try:
            if jwt.get_unverified_header(value).get("typ") != typ:
                return None
            return jwt.decode(
                value,
                self._key.public_key(),
                algorithms=["EdDSA"],
                issuer=self._issuer,
                audience=audience,
                options={"require": ["exp", "iat", "iss", "aud", "jti"]},
            )
        except jwt.PyJWTError:
            return None


class UserIdentity:
    """Builds the identity headers of one downstream call."""

    def __init__(
        self,
        registry: Callable[[], Registry],
        *,
        exchanger: TokenExchanger | None = None,
        signer: DelegationSigner | None = None,
        clock: Callable[[], float] = time.time,
    ) -> None:
        self._registry = registry
        self._exchanger = exchanger
        self._signer = signer
        self._clock = clock
        # (tenant, user, acting client, scope): one user never gets another's token.
        self._cache: dict[tuple[str, str, str, str], tuple[float, str]] = {}

    @property
    def signer(self) -> DelegationSigner | None:
        return self._signer

    async def headers(
        self,
        principal: Principal,
        token: str | None,
        agent: AgentManifest,
        *,
        chain_root: str,
        chain_expires: float,
    ) -> dict[str, str]:
        """Empty for an agent that is not called with the user's identity. For an agent that
        needs a grant only the user's token: its limits come from the grant (ADR 0016)."""
        if agent.credential.type != "obo":
            return {}
        if (
            not token
            or principal.user_id is None
            or not principal.tenant_id
            or principal.expires_at is None
        ):
            raise IdentityError("no_user")
        now = self._clock()
        if principal.expires_at <= now:
            raise IdentityError("token_expired")
        scope = agent.credential.scope
        if self._exchanger is None or scope is None:
            raise IdentityError("not_configured")
        limits = self._limits(principal, agent, now, chain_root, chain_expires)
        key = (principal.tenant_id, principal.user_id, principal.client_id, scope)
        cached = self._cache.get(key)
        if cached is not None and now < cached[0]:
            value = cached[1]
        else:
            fresh = await self._exchanger.exchange(token, scope)
            value = fresh.token
            until = min(
                fresh.expires_at - EXPIRY_MARGIN_SECONDS,
                principal.expires_at,
                now + MAX_CACHE_SECONDS,
            )
            if len(self._cache) >= MAX_CACHED:
                self._cache = {k: v for k, v in self._cache.items() if v[0] > now}
                if len(self._cache) >= MAX_CACHED:
                    self._cache.clear()
            self._cache[key] = (until, value)
        return {"Authorization": f"Bearer {value}", **limits}

    def _limits(
        self,
        principal: Principal,
        agent: AgentManifest,
        now: float,
        chain_root: str,
        chain_expires: float,
    ) -> dict[str, str]:
        rule = agent.delegation
        if rule is None or agent.requires_grant:
            return {}
        actor = rule.actor()
        if self._signer is None or actor is None:
            raise IdentityError("not_configured")
        tools = rule.tools
        caller = self._registry().callers.get(principal.caller) if principal.caller else None
        if caller is not None and caller.tools is not None:
            tools = tools & caller.tools  # a client's limit only narrows the agent's
        assert principal.expires_at is not None
        expires = min(now + ASSERTION_SECONDS, principal.expires_at, chain_expires)
        if expires <= now:
            raise IdentityError("chain_expired")
        return {
            HEADER: self._signer.sign(
                {
                    "aud": rule.audience,
                    "iat": int(now),
                    "exp": int(expires),
                    "tid": principal.tenant_id,
                    "sub": principal.user_id,
                    "actor": actor,
                    "origin": principal.caller or principal.client_id,
                    "chain": chain_root,
                    "tools": sorted(tools),
                }
            )
        }
