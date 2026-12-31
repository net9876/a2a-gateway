"""User mode: the agent works for the signed-in user, never as itself (ADR 0015).

The A2A Gateway sends a token for the user with this agent as audience. The agent checks it
(signature, issuer, audience, expiry, scope, and that the gateway is the acting client),
exchanges it at Entra for a token for the MCP Gateway (on-behalf-of) and passes on the signed
limits it received. It cannot change those: they are bound to the user and to this agent.

There is no fallback: without a valid user token the agent answers 401, and a failed exchange
fails the task.
"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator, Awaitable, Callable, Mapping
from contextlib import asynccontextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field
from typing import Any
from weakref import WeakKeyDictionary

import httpx2
import jwt
from a2a.auth.user import User
from a2a.server.context import ServerCallContext
from a2a.server.routes.common import ServerCallContextBuilder
from mcp import Client
from mcp.client.streamable_http import streamable_http_client
from starlette.requests import Request
from starlette.responses import JSONResponse
from starlette.types import ASGIApp, Receive, Scope, Send

from payment_hold.analyst import CallTool, ConnectTools
from payment_hold.tools import REPLY_SECONDS, tool_caller

DELEGATION_HEADER = "A2A-Gateway-Delegation"
CHAIN_HEADER = "A2A-Gateway-Chain"
GRANT_HEADER = "A2A-Gateway-Grant"
SCOPE_NAME = "Agent.Access"
STATE_CALLER = "payment_hold.caller"
CARD_PATH = "/.well-known/agent-card.json"
EXCHANGE_SCOPE = "api://AzureADTokenExchange/.default"

# The record-level server, not the machine-only one the agent uses as itself.
USER_TOOLS = {
    "get_payment": "minibank-payments.get_payment",
    "get_hold_policy": "minibank-policy-mcp.get_hold_policy",
}

KeyFor = Callable[[str], Any]
"""The signing key for a token (blocking)."""
Exchange = Callable[[str], Awaitable[str]]
"""The user's token for this agent in, their token for the MCP Gateway out."""


@dataclass(frozen=True)
class Caller(User):
    tenant_id: str
    user_id: str
    token: str = field(repr=False)
    delegation: str = field(repr=False)
    # Specialists only (ADR 0016): what goes back to the A2A Gateway with their own calls.
    chain: str = field(default="", repr=False)
    grant: str = field(default="", repr=False)

    @property
    def is_authenticated(self) -> bool:
        return True

    @property
    def user_name(self) -> str:
        """Owns the task in the task store: other users of the same gateway do not find it."""
        return f"{self.tenant_id}/{self.user_id}"


class ExchangeFailed(RuntimeError):
    pass


@dataclass(frozen=True)
class TokenRules:
    issuer: str
    audience: str
    gateway_client_id: str
    """The only application that may act for users here."""


class RequireUser:
    """Replaces the shared bearer of machine mode. The card stays readable."""

    def __init__(
        self, app: ASGIApp, rules: TokenRules, key_for: KeyFor, *, grants: bool = False
    ) -> None:
        """``grants``: under a task grant only messages carry the signed limits; reading a task
        does not, and the executor refuses to work without them."""
        self._grants = grants
        if not rules.audience or not rules.gateway_client_id:
            raise ValueError("user mode needs an audience and the gateway's client ID")
        self._app, self._rules, self._key_for = app, rules, key_for

    async def _caller(self, request: Request) -> Caller | None:
        scheme, _, token = request.headers.get("authorization", "").partition(" ")
        limits = request.headers.getlist(DELEGATION_HEADER)
        chain = request.headers.getlist(CHAIN_HEADER)
        grant = request.headers.getlist(GRANT_HEADER)
        enough = len(limits) == 1 or (self._grants and not limits)
        if scheme.lower() != "bearer" or not enough or len(chain) > 1 or len(grant) > 1:
            return None
        try:
            claims = jwt.decode(
                token,
                key=await asyncio.to_thread(self._key_for, token),
                algorithms=["RS256"],
                audience=self._rules.audience,
                issuer=self._rules.issuer,
                leeway=30,
                options={"require": ["exp", "iat", "iss", "aud", "tid", "oid", "azp"]},
            )
        except jwt.PyJWTError:
            return None
        if SCOPE_NAME not in str(claims.get("scp", "")).split():
            return None  # app-only tokens have no scp
        if claims["azp"] != self._rules.gateway_client_id:
            return None
        return Caller(
            str(claims["tid"]),
            str(claims["oid"]),
            token,
            limits[0] if limits else "",
            chain[0] if chain else "",
            grant[0] if grant else "",
        )

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] == "http" and scope["path"] != CARD_PATH:
            request = Request(scope)
            caller = await self._caller(request)
            if caller is None:
                await JSONResponse({"error": "unauthorized"}, status_code=401)(scope, receive, send)
                return
            request.state.caller = caller
        await self._app(scope, receive, send)


class UserContextBuilder(ServerCallContextBuilder):
    def build(self, request: Request) -> ServerCallContext:
        caller: Caller = request.state.caller
        # Only in Caller, which hides them.
        private = {"authorization"} | {
            h.lower() for h in (DELEGATION_HEADER, CHAIN_HEADER, GRANT_HEADER)
        }
        headers = {k: v for k, v in request.headers.items() if k not in private}
        return ServerCallContext(user=caller, state={"headers": headers, STATE_CALLER: caller})


# Set by the executor for the one analysis it runs, read when that analysis opens its tools.
ACTING_FOR: ContextVar[Caller | None] = ContextVar("payment_hold_acting_for", default=None)


def user_tools(
    url: str,
    exchange: Exchange,
    *,
    timeout: float = REPLY_SECONDS,
    transport: httpx2.AsyncBaseTransport | None = None,
    names: Mapping[str, str] = USER_TOOLS,
) -> ConnectTools:
    @asynccontextmanager
    async def connect(trace_headers: dict[str, str]) -> AsyncIterator[CallTool]:
        caller = ACTING_FOR.get()
        if caller is None:
            raise ExchangeFailed("no user for this analysis")
        headers = {
            **trace_headers,
            "Authorization": f"Bearer {await exchange(caller.token)}",
            DELEGATION_HEADER: caller.delegation,
        }
        async with (
            httpx2.AsyncClient(headers=headers, timeout=timeout, transport=transport) as http,
            Client(streamable_http_client(url, http_client=http), cache=None) as client,
        ):
            yield tool_caller(client, names)

    return connect


def user_model_token(exchange: Exchange) -> Callable[[], Awaitable[str]]:
    """The user's token for the Model Gateway: exchanged once per analysis, for its user only.
    Without a user there is no token, and never the agent's own (ADR 0015)."""
    known: WeakKeyDictionary[Caller, str] = WeakKeyDictionary()

    async def token() -> str:
        caller = ACTING_FOR.get()
        if caller is None:
            raise ExchangeFailed("no user for this analysis")
        if caller not in known:
            known[caller] = await exchange(caller.token)
        return known[caller]

    return token


def entra_exchange(
    *,
    token_url: str,
    client_id: str,
    scope: str,
    client_assertion: Callable[[], Awaitable[str]],
    transport: httpx2.AsyncBaseTransport | None = None,
) -> Exchange:
    """On-behalf-of at Entra. Not cached: one exchange per analysis, for one user."""

    async def exchange(token: str) -> str:
        async with httpx2.AsyncClient(transport=transport, timeout=10.0) as http:
            response = await http.post(
                token_url,
                data={
                    "grant_type": "urn:ietf:params:oauth:grant-type:jwt-bearer",
                    "client_id": client_id,
                    "client_assertion_type": (
                        "urn:ietf:params:oauth:client-assertion-type:jwt-bearer"
                    ),
                    "client_assertion": await client_assertion(),
                    "assertion": token,
                    "scope": scope,
                    "requested_token_use": "on_behalf_of",
                },
            )
        value = response.json().get("access_token") if response.status_code == 200 else None
        if not isinstance(value, str) or not value:
            raise ExchangeFailed("Entra did not issue a token for the next hop")
        return value

    return exchange
