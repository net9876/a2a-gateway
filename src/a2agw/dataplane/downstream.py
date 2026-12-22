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
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any, cast

import anyio
import httpx
from a2a.client import Client, ClientConfig, ClientFactory
from a2a.client.card_resolver import parse_agent_card
from a2a.types import AgentCard
from a2a.utils.constants import TransportProtocol

from a2agw.audit.events import AuditEvent, AuditSink
from a2agw.registry.cards import CardError, card_pin, downstream_card, gateway_card
from a2agw.registry.manifests import AgentManifest, ManifestError, Registry
from a2agw.registry.signatures import SignatureRejected, verify_card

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

    def gateway_url(self, alias: str) -> str:
        return f"{self._public_url}/agents/{alias}"

    def manifest(self, alias: str) -> AgentManifest | None:
        return self.registry.agents.get(alias)

    async def resolve(self, alias: str) -> ResolvedAgent | None:
        """The ready agent, or None if unknown, not approved, unreachable or mis-pinned."""
        manifest = self.registry.agents.get(alias)
        if manifest is None or manifest.state != "approved":
            return None
        now = self._clock()
        current = self._agents.get(alias)
        if current is not None and now - current.checked_at < self._ttl:
            return current
        failure = self._failures.get(alias)
        if current is None and failure is not None and now - failure.at < self._failure_ttl:
            return None
        async with self._lock:
            return await self._refresh(manifest, now)

    async def _refresh(self, manifest: AgentManifest, now: float) -> ResolvedAgent | None:
        alias = manifest.alias
        current = self._agents.get(alias)
        if current is not None and now - current.checked_at < self._ttl:
            return current  # refreshed by a concurrent caller
        http = current.http if current is not None else self._new_http(manifest)
        if http is None:
            return self._fail(alias, "credential_missing", now)
        try:
            resp = await http.get(manifest.card_url)
            resp.raise_for_status()
            card_json = cast(dict[str, Any], resp.json())
        except (httpx.HTTPError, ValueError):
            log.warning("card fetch failed for %s", alias)
            return self._fail(alias, "card_unavailable", now, http)

        try:
            pin = card_pin(card_json)
        except CardError:
            return self._fail(alias, "card_invalid", now, http)
        if manifest.card_sha256 == "unpinned" or pin != manifest.card_sha256:
            self._audit(
                AuditEvent(
                    event="registry.pin_mismatch",
                    decision="deny",
                    reason="card_changed",
                    alias=alias,
                )
            )
            return self._fail(alias, "pin_mismatch", now, http)

        try:
            card = parse_agent_card(dict(card_json))
        except Exception:
            log.warning("card for %s is not usable", alias, exc_info=True)
            return self._fail(alias, "card_invalid", now, http)
        # Checked on every fetch: the pin leaves ``signatures`` out, so it does not see a
        # signature that was removed or replaced (REG-008).
        try:
            verify_card(card, manifest.card_keys)
        except SignatureRejected as e:
            self._audit(
                AuditEvent(
                    event="registry.signature_rejected",
                    decision="deny",
                    reason=e.code,
                    alias=alias,
                )
            )
            return self._fail(alias, e.code, now, http)

        if current is not None and current.pin == pin:
            current.checked_at = now
            return current

        try:
            client_card, version = downstream_card(card, manifest.endpoint)
        except Exception:
            log.warning("card for %s is not usable", alias, exc_info=True)
            return self._fail(alias, "card_invalid", now, http)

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
        return resolved

    def _new_http(self, manifest: AgentManifest) -> httpx.AsyncClient | None:
        try:
            bearer = manifest.credential.bearer()
        except ManifestError:
            log.error("downstream credential for %s is not configured", manifest.alias)
            return None
        http = self._http_factory(manifest)
        # Only the agent's own credential is ever sent (IDN-003, SEC-001).
        http.headers.pop("Authorization", None)
        if bearer:
            http.headers["Authorization"] = f"Bearer {bearer}"
        return http

    def _fail(
        self, alias: str, reason: str, now: float, http: httpx.AsyncClient | None = None
    ) -> None:
        stale = self._agents.pop(alias, None)
        self._failures[alias] = _Failure(reason, now)
        # Closed on shutdown, not here: closing now would cut streams still in flight.
        for client in {stale.http if stale else None, http} - {None}:
            assert client is not None
            if client not in self._retired:
                self._retired.append(client)
        return None

    def replace_registry(self, registry: Registry) -> None:
        """Switch to a new registry (REG-007). Agents whose manifest changed or vanished are
        dropped from the cache and resolved again from their new manifest on next use."""
        for alias, current in list(self._agents.items()):
            if registry.agents.get(alias) != current.manifest:
                del self._agents[alias]
                if current.http not in self._retired:
                    self._retired.append(current.http)
        for alias in list(self._failures):
            if registry.agents.get(alias) != self.registry.agents.get(alias):
                del self._failures[alias]
        self.registry = registry

    def failure_reason(self, alias: str) -> str | None:
        failure = self._failures.get(alias)
        return failure.reason if failure else None

    async def aclose(self) -> None:
        for agent in self._agents.values():
            await agent.http.aclose()
        for http in self._retired:
            await http.aclose()
        self._agents.clear()
