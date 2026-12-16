"""HTTP endpoints: per-agent card and JSON-RPC (D1), agent listing, health.

Order on every agent endpoint: authenticate (401) → policy (unknown and denied are both 404,
AUZ-001) → resolve the pinned card (503 if unavailable) → request size (413, PROTO-005) →
a2a-sdk dispatcher.
"""

from __future__ import annotations

import logging
import uuid
from dataclasses import dataclass

from a2a.server.context import ServerCallContext
from a2a.server.request_handlers.response_helpers import agent_card_to_dict
from a2a.server.routes.common import ServerCallContextBuilder
from a2a.server.routes.jsonrpc_dispatcher import JsonRpcDispatcher
from a2a.utils.constants import AGENT_CARD_WELL_KNOWN_PATH
from starlette.requests import Request
from starlette.responses import JSONResponse, Response
from starlette.routing import Route

from a2agw.audit.events import AuditEvent, AuditSink
from a2agw.dataplane.downstream import Catalog, ResolvedAgent
from a2agw.dataplane.handler import STATE_AGENT, STATE_PRINCIPAL, STATE_REQUEST_ID
from a2agw.identity.principal import Principal
from a2agw.identity.tokens import AuthError, EntraTokenVerifier
from a2agw.policy.pdp import AccessPolicy, Action, Decision, policy_input, registry_data
from a2agw.registry.manifests import Registry

log = logging.getLogger(__name__)

# Never handed to the handler, the policy input or the audit (IDN-004, SEC-001).
_STRIPPED_HEADERS = frozenset({"authorization", "cookie", "proxy-authorization"})

SUSPENDED = "a2agw.suspended"


class GatewayContextBuilder(ServerCallContextBuilder):
    """Builds the SDK call context from what the gateway's route already established."""

    def build(self, request: Request) -> ServerCallContext:
        headers = {k: v for k, v in request.headers.items() if k.lower() not in _STRIPPED_HEADERS}
        return ServerCallContext(
            state={
                "headers": headers,
                STATE_PRINCIPAL: request.state.principal,
                STATE_AGENT: request.state.agent,
                STATE_REQUEST_ID: request.state.request_id,
            }
        )


def _unauthorized() -> Response:
    return JSONResponse(
        {"error": "unauthorized"},
        status_code=401,
        headers={"WWW-Authenticate": 'Bearer error="invalid_token"'},
    )


def _not_found() -> Response:
    return JSONResponse({"error": "not_found"}, status_code=404)


class _TooLarge(Exception):
    pass


async def _read_body(request: Request, limit: int) -> None:
    """Read the body once, refusing it past ``limit`` bytes without buffering the rest
    (PROTO-005). The SDK dispatcher then reads the cached body."""
    declared = request.headers.get("content-length")
    if declared is not None:
        try:
            too_large = int(declared) > limit
        except ValueError:
            too_large = True
        if too_large:
            raise _TooLarge
    body = bytearray()
    async for chunk in request.stream():
        body += chunk
        if len(body) > limit:
            raise _TooLarge
    request._body = bytes(body)  # pyright: ignore[reportAttributeAccessIssue]


@dataclass(slots=True)
class Gateway:
    catalog: Catalog
    verifier: EntraTokenVerifier
    policy: AccessPolicy
    dispatcher: JsonRpcDispatcher
    audit: AuditSink
    max_request_bytes: int = 1024 * 1024
    _policy_loaded: bool = False

    async def authenticate(self, request: Request, request_id: str) -> Principal | Response:
        auth = request.headers.get("authorization", "")
        scheme, _, token = auth.partition(" ")
        if scheme.lower() != "bearer" or not token:
            self.audit(
                AuditEvent(
                    event="auth.rejected",
                    decision="deny",
                    reason="missing_token",
                    request_id=request_id,
                )
            )
            return _unauthorized()
        try:
            return await self.verifier.verify(token.strip())
        except AuthError as e:
            self.audit(
                AuditEvent(
                    event="auth.rejected",
                    decision="deny",
                    reason=e.failure.code,
                    client_id=e.failure.client_id,
                    request_id=request_id,
                )
            )
            return _unauthorized()

    async def replace_registry(self, registry: Registry) -> None:
        """Enforce a new registry snapshot (REG-007): catalog, then policy data."""
        self.catalog.replace_registry(registry)
        await self.reload_policy_data()

    def _suspended(self, principal: Principal, alias: str) -> str | None:
        """Kill switch, checked before the policy decision point (REG-007)."""
        suspended = self.catalog.registry.suspended
        if alias in suspended.agents:
            return "agent is suspended"
        if principal.caller is not None and principal.caller in suspended.callers:
            return "caller is suspended"
        return None

    async def reload_policy_data(self) -> None:
        """Send the registry to the policy decision point (startup and registry changes)."""
        await self.policy.load_data(registry_data(self.catalog.registry))
        self._policy_loaded = True

    async def _decide(
        self, principal: Principal, action: Action, alias: str, request_id: str
    ) -> Decision:
        reason = self._suspended(principal, alias)
        if reason is not None:
            return Decision(False, SUSPENDED, reason)
        if not self._policy_loaded:
            await self.reload_policy_data()
        return await self.policy.decide(policy_input(principal, action, alias, request_id))

    async def _admit(
        self, request: Request, action: Action
    ) -> tuple[Principal, ResolvedAgent] | Response:
        request_id = uuid.uuid4().hex
        request.state.request_id = request_id
        principal = await self.authenticate(request, request_id)
        if isinstance(principal, Response):
            return principal
        alias = request.path_params["alias"]
        decision = await self._decide(principal, action, alias, request_id)
        if not decision.allow:
            self.audit(
                AuditEvent(
                    event="access.denied",
                    decision="deny",
                    reason=decision.reason,
                    policy_id=decision.policy_id,
                    alias=alias,
                    request_id=request_id,
                ).with_principal(principal)
            )
            if decision.unavailable:  # fail closed, but say it is the gateway (AUZ-003)
                return JSONResponse({"error": "policy_unavailable"}, status_code=503)
            return _not_found()
        agent = await self.catalog.resolve(alias)
        if agent is None:
            self.audit(
                AuditEvent(
                    event="access.unavailable",
                    decision="error",
                    reason=self.catalog.failure_reason(alias) or "unavailable",
                    alias=alias,
                    request_id=request_id,
                ).with_principal(principal)
            )
            return JSONResponse({"error": "agent_unavailable"}, status_code=503)
        return principal, agent

    async def rpc(self, request: Request) -> Response:
        admitted = await self._admit(request, "agent.call")
        if isinstance(admitted, Response):
            return admitted
        principal, agent = admitted
        try:
            await _read_body(request, self.max_request_bytes)
        except _TooLarge:
            self.audit(
                AuditEvent(
                    event="request.rejected",
                    decision="deny",
                    reason="request_too_large",
                    alias=agent.manifest.alias,
                    request_id=request.state.request_id,
                ).with_principal(principal)
            )
            return JSONResponse({"error": "request_too_large"}, status_code=413)
        request.state.principal, request.state.agent = principal, agent
        return await self.dispatcher.handle_requests(request)

    async def card(self, request: Request) -> Response:
        admitted = await self._admit(request, "agent.discover")
        if isinstance(admitted, Response):
            return admitted
        _, agent = admitted
        return JSONResponse(agent_card_to_dict(agent.card), headers={"Cache-Control": "no-store"})

    async def list_agents(self, request: Request) -> Response:
        """Approved agents the caller may call (REG-005)."""
        request_id = uuid.uuid4().hex
        principal = await self.authenticate(request, request_id)
        if isinstance(principal, Response):
            return principal
        items = [
            {
                "alias": m.alias,
                "name": m.name,
                "card_url": self.catalog.gateway_url(m.alias) + AGENT_CARD_WELL_KNOWN_PATH,
            }
            for m in self.catalog.registry.agents.values()
            if (await self._decide(principal, "agent.discover", m.alias, request_id)).allow
        ]
        return JSONResponse({"agents": sorted(items, key=lambda i: i["alias"])})

    async def healthz(self, request: Request) -> Response:
        return JSONResponse({"status": "ok"})

    async def readyz(self, request: Request) -> Response:
        approved = [m for m in self.catalog.registry.agents.values() if m.state == "approved"]
        ready = bool(approved)
        return JSONResponse(
            {"status": "ready" if ready else "not_ready", "approved_agents": len(approved)},
            status_code=200 if ready else 503,
        )

    def routes(self) -> list[Route]:
        return [
            Route("/healthz", self.healthz, methods=["GET"]),
            Route("/readyz", self.readyz, methods=["GET"]),
            Route("/agents", self.list_agents, methods=["GET"]),
            Route("/agents/{alias}" + AGENT_CARD_WELL_KNOWN_PATH, self.card, methods=["GET"]),
            Route("/agents/{alias}", self.rpc, methods=["POST"]),
        ]
