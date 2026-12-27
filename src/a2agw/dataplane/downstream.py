"""Resolved agents: pinned card plus a2a-sdk clients bound to the manifest endpoint.

``Catalog.resolve`` fetches the downstream card, checks the pin (REG-003) and, when the
manifest names keys, the card signature (REG-008), and builds two
clients per agent (non-streaming and streaming) over one ``httpx.AsyncClient`` that carries
only the agent's own credential (IDN-003). Cards are re-fetched and re-checked after
``card_ttl_seconds``; a changed card makes the agent unavailable until it is re-pinned.
"""

from __future__ import annotations

import logging
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass

import anyio
import httpx
from a2a.client import Client, ClientConfig, ClientFactory
from a2a.types import AgentCard
from a2a.utils.constants import TransportProtocol

from a2agw.audit.events import AuditSink
from a2agw.dataplane.revalidate import rejection_event
from a2agw.registry.cards import downstream_card, gateway_card
from a2agw.registry.manifests import AgentManifest, ManifestError, Registry
from a2agw.registry.verify import CardCheck, check_card

log = logging.getLogger(__name__)

HttpClientFactory = Callable[[AgentManifest], httpx.AsyncClient]


def default_http_client_factory(
    request_timeout: float = 60.0, connect_timeout: float = 5.0
) -> HttpClientFactory:
    def make(_agent: AgentManifest) -> httpx.AsyncClient:
        return httpx.AsyncClient(
            timeout=httpx.Timeout(request_timeout, connect=connect_timeout),
            follow_redirects=False,
        )

    return make


def open_client(manifest: AgentManifest, factory: HttpClientFactory) -> httpx.AsyncClient:
    """A client that carries only the agent's own credential (IDN-003, SEC-001). Raises
    ``ManifestError`` if that credential is not configured here."""
    try:
        bearer = manifest.credential.bearer()
    except ManifestError:
        log.error("downstream credential for %s is not configured", manifest.alias)
        raise
    http = factory(manifest)
    http.headers.pop("Authorization", None)
    if bearer:
        http.headers["Authorization"] = f"Bearer {bearer}"
    return http


def _client(http: httpx.AsyncClient, card: AgentCard, *, streaming: bool) -> Client:
    config = ClientConfig(
        httpx_client=http,
        streaming=streaming,
        supported_protocol_bindings=[
            TransportProtocol.JSONRPC.value,
            TransportProtocol.HTTP_JSON.value,
        ],
    )
    return ClientFactory(config).create(card)


@dataclass(slots=True)
class ResolvedAgent:
    manifest: AgentManifest
    pin: str
    card: AgentCard
    """The gateway's card for this agent (REG-004), without interface URLs."""
    outbound_version: str
    client: Client
    stream_client: Client
    http: httpx.AsyncClient
    checked_at: float


@dataclass(slots=True)
class _Failure:
    reason: str
    at: float


class Catalog:
    def __init__(
        self,
        registry: Registry,
        *,
        public_url: str,
        http_factory: HttpClientFactory,
        audit: AuditSink,
        card_ttl_seconds: float = 300.0,
        failure_ttl_seconds: float = 30.0,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self.registry = registry
        self._public_url = public_url.rstrip("/")
        self._http_factory = http_factory
        self._audit = audit
        self._ttl = card_ttl_seconds
        self._failure_ttl = failure_ttl_seconds
        self._clock = clock
        self._agents: dict[str, ResolvedAgent] = {}
        self._failures: dict[str, _Failure] = {}
        self._retired: list[httpx.AsyncClient] = []
        self._lock = anyio.Lock()
        self.on_rejected: Callable[[AgentManifest, CardCheck], Awaitable[None]] | None = None
        """Told when a call finds a changed card, to block the agent everywhere (REG-009)."""

    def gateway_url(self, alias: str) -> str:
        return f"{self._public_url}/agents/{alias}"

    def manifest(self, alias: str) -> AgentManifest | None:
        return self.registry.agents.get(alias)

    async def resolve(self, alias: str) -> ResolvedAgent | None:
        """The ready agent, or None if unknown, not approved, unreachable or mis-pinned."""
        manifest = self.registry.agents.get(alias)
        if manifest is None or manifest.state != "approved" or self._blocked(alias) is not None:
            return None
        now = self._clock()
        current = self._agents.get(alias)
        if current is not None and now - current.checked_at < self._ttl:
            return current
        failure = self._failures.get(alias)
        if current is None and failure is not None and now - failure.at < self._failure_ttl:
            return None
        async with self._lock:
            agent, rejected = await self._refresh(manifest, now)
        if rejected is not None and self.on_rejected is not None:
            await self.on_rejected(manifest, rejected)
        return agent

    async def _refresh(
        self, manifest: AgentManifest, now: float
    ) -> tuple[ResolvedAgent | None, CardCheck | None]:
        """The agent, or None and, if its card was judged and refused, that check."""
        alias = manifest.alias
        current = self._agents.get(alias)
        if current is not None and now - current.checked_at < self._ttl:
            return current, None  # refreshed by a concurrent caller
        try:
            http = current.http if current is not None else self.open_client(manifest)
        except ManifestError:
            return self._fail(alias, "credential_missing", now), None
        check = await check_card(manifest, http)
        if self.registry.agents.get(alias) != manifest or self._blocked(alias) is not None:
            # The registry changed during the fetch: this answer is about the old manifest.
            self._agents.pop(alias, None)
            self._retire(http)
            return None, None
        if check.outcome == "unavailable":
            log.warning("card fetch failed for %s", alias)
            return self._fail(alias, check.reason, now, http), None
        if check.outcome == "rejected":
            self._audit(rejection_event(alias, check.reason))
            return self._fail(alias, check.reason, now, http), check
        pin, card = check.pin, check.card
        assert pin is not None and card is not None

        if current is not None and current.pin == pin:
            current.checked_at = now
            return current, None

        try:
            client_card, version = downstream_card(card, manifest.endpoint)
        except Exception:
            log.warning("card for %s is not usable", alias, exc_info=True)
            return self._fail(alias, "card_invalid", now, http), None

        resolved = ResolvedAgent(
            manifest=manifest,
            pin=pin,
            card=gateway_card(card, self.gateway_url(alias)),
            outbound_version=version,
            client=_client(http, client_card, streaming=False),
            stream_client=_client(http, client_card, streaming=True),
            http=http,
            checked_at=now,
        )
        self._agents[alias] = resolved
        self._failures.pop(alias, None)
        return resolved, None

    def _blocked(self, alias: str) -> str | None:
        """Reason a card check blocked the agent on every replica (REG-009)."""
        entry = self.registry.cards.get(alias)
        return entry.reason if entry is not None and entry.status == "blocked" else None

    def open_client(self, manifest: AgentManifest) -> httpx.AsyncClient:
        return open_client(manifest, self._http_factory)

    def _retire(self, http: httpx.AsyncClient) -> None:
        """Closed on shutdown, not here: closing now would cut streams still in flight."""
        if http not in self._retired:
            self._retired.append(http)

    def _fail(
        self, alias: str, reason: str, now: float, http: httpx.AsyncClient | None = None
    ) -> None:
        stale = self._agents.pop(alias, None)
        self._failures[alias] = _Failure(reason, now)
        for client in {stale.http if stale else None, http} - {None}:
            assert client is not None
            self._retire(client)
        return None

    def replace_registry(self, registry: Registry) -> None:
        """Switch to a new registry (REG-007). Agents whose manifest changed or vanished, or
        whose card check failed (REG-009), are dropped from the cache and resolved again on
        next use. A changed card state also ends the wait after a failure."""
        previous, self.registry = self.registry, registry
        for alias, current in list(self._agents.items()):
            if registry.agents.get(alias) != current.manifest or self._blocked(alias) is not None:
                del self._agents[alias]
                self._retire(current.http)
        for alias in list(self._failures):
            if registry.agents.get(alias) != previous.agents.get(alias) or registry.cards.get(
                alias
            ) != previous.cards.get(alias):
                del self._failures[alias]

    def failure_reason(self, alias: str) -> str | None:
        blocked = self._blocked(alias)
        if blocked is not None:
            return blocked
        failure = self._failures.get(alias)
        return failure.reason if failure else None

    async def aclose(self) -> None:
        for agent in self._agents.values():
            await agent.http.aclose()
        for http in self._retired:
            await http.aclose()
        self._agents.clear()
