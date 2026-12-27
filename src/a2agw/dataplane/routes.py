"""HTTP endpoints: per-agent card, JSON-RPC and HTTP+JSON (D1, D12), agent listing, health.

Order on every agent endpoint: authenticate (401) → policy (unknown and denied are both 404,
AUZ-001) → delegation chain for calls (400/403, DLG-001) → resolve the pinned card (503 if
unavailable) → request size (413, PROTO-005) → a2a-sdk dispatcher.
"""

from __future__ import annotations

import logging
import math
import uuid
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import Any

import anyio
from a2a.server.context import ServerCallContext
from a2a.server.request_handlers.response_helpers import agent_card_to_dict
from a2a.server.routes.common import ServerCallContextBuilder
from a2a.server.routes.jsonrpc_dispatcher import JsonRpcDispatcher
from a2a.server.routes.rest_dispatcher import RestDispatcher
from a2a.utils.constants import AGENT_CARD_WELL_KNOWN_PATH, TransportProtocol
from starlette.requests import Request
from starlette.responses import JSONResponse, Response
from starlette.routing import Route
from starlette.types import Receive, Scope, Send

from a2agw.audit.events import AuditEvent, AuditSink
from a2agw.dataplane import delegation, tracing
from a2agw.dataplane.admission import (
    AdmissionStore,
    AdmissionUnavailable,
    Refusal,
    TrafficLimits,
)
from a2agw.dataplane.delegation import Chain, ChainSigner, Rejection
from a2agw.dataplane.downstream import Catalog, ResolvedAgent
from a2agw.dataplane.handler import (
    STATE_AGENT,
    STATE_BINDING,
    STATE_CHAIN,
    STATE_OUTBOUND,
    STATE_PRINCIPAL,
    STATE_REQUEST_ID,
)
from a2agw.identity.on_behalf_of import IdentityError, UserIdentity
from a2agw.identity.principal import Principal
from a2agw.identity.tokens import AuthError, EntraTokenVerifier
from a2agw.policy.pdp import AccessPolicy, Action, Decision, policy_input, registry_data
from a2agw.registry.manifests import Registry

log = logging.getLogger(__name__)

# Never handed to the handler, the policy input or the audit (IDN-004, SEC-001).
_STRIPPED_HEADERS = frozenset({"authorization", "cookie", "proxy-authorization"})

SUSPENDED = "a2agw.suspended"

Endpoint = Callable[[Request], Awaitable[Response]]


class GatewayContextBuilder(ServerCallContextBuilder):
    """Builds the SDK call context from what the gateway's route already established.

    Caller headers are kept only for reading (the A2A version); what goes downstream is
    ``STATE_OUTBOUND``, built here by the gateway (IDN-003, DLG-001)."""

    def __init__(self, signer: ChainSigner | None = None) -> None:
        self._signer = signer

    def build(self, request: Request) -> ServerCallContext:
        headers = {k: v for k, v in request.headers.items() if k.lower() not in _STRIPPED_HEADERS}
        chain: Chain | None = getattr(request.state, "chain", None)
        outbound: dict[str, str] = {}
        if chain is not None and self._signer is not None:
            outbound[delegation.HEADER] = self._signer.encode(chain)
        outbound.update(getattr(request.state, "identity_headers", {}))  # ADR 0015
        return ServerCallContext(
            state={
                "headers": headers,
                STATE_PRINCIPAL: request.state.principal,
                STATE_AGENT: request.state.agent,
                STATE_REQUEST_ID: request.state.request_id,
                STATE_BINDING: request.state.binding,
                STATE_CHAIN: chain,
                STATE_OUTBOUND: outbound,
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


_LIMIT_ERRORS = {
    "rate": "rate_limited",
    "concurrency": "concurrency_limited",
    "budget": "budget_exhausted",
}


class _AfterResponse(Response):
    """Runs ``after`` once the wrapped response has been sent, streams included, or the
    client went away: frees the call's concurrency slots (BUD-001)."""

    def __init__(self, inner: Response, after: Callable[[], Awaitable[None]]) -> None:
        self._inner = inner
        self._after = after
        self.status_code = inner.status_code
        self.background = None

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        try:
            await self._inner(scope, receive, send)
        finally:
            await self._after()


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
    rest: RestDispatcher
    audit: AuditSink
    signer: ChainSigner
    admission: AdmissionStore
    limits: TrafficLimits
    user_identity: UserIdentity
    max_request_bytes: int = 1024 * 1024
    max_delegation_depth: int = 4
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
            principal = await self.verifier.verify(token.strip())
            if principal.user_id is not None:
                # For the on-behalf-of exchange only (ADR 0015); never sent to an agent.
                request.state.user_token = token.strip()
            return principal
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
        if action == "agent.call":
            chain = self._chain(request, principal, alias, request_id)
            if isinstance(chain, Response):
                return chain
            request.state.chain = chain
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

    def _chain(
        self, request: Request, principal: Principal, alias: str, request_id: str
    ) -> Chain | Response:
        """Delegation chain for a call to ``alias`` (DLG-001), checked after the policy so
        that unknown agents still look the same as forbidden ones."""
        caller_agent: str | None = None
        if principal.kind == "agent" and principal.caller is not None:
            manifest = self.catalog.registry.callers.get(principal.caller)
            caller_agent = manifest.agent if manifest is not None else None
        result = delegation.extend(
            self.signer,
            request.headers.get(delegation.HEADER),
            caller_agent=caller_agent,
            target=alias,
            max_depth=self.max_delegation_depth,
        )
        if isinstance(result, Rejection):
            self.audit(
                AuditEvent(
                    event="delegation.rejected",
                    decision="deny",
                    reason=result.reason,
                    policy_id=f"a2agw.{result.code}",
                    alias=alias,
                    request_id=request_id,
                ).with_principal(principal)
            )
            return JSONResponse({"error": result.code}, status_code=result.status)
        return result

    async def _traced(self, request: Request, endpoint: Endpoint) -> Response:
        """Run ``endpoint`` inside the request span (OBS-001). The span ends once the
        response has been sent, so a stream is measured to its end."""
        span, token = tracing.start_request(request.headers, request.path_params["alias"])
        try:
            response = await endpoint(request)
        except BaseException:
            tracing.end_request(span, token, 500)
            raise

        async def end() -> None:
            tracing.end_request(span, token, response.status_code)

        return _AfterResponse(response, end)

    async def rpc(self, request: Request) -> Response:
        return await self._traced(
            request,
            lambda r: self._call(r, TransportProtocol.JSONRPC, self.dispatcher.handle_requests),
        )

    def _rest(self, dispatch: Endpoint) -> Endpoint:
        """An HTTP+JSON endpoint (PROTO-006). It passes the same gates as JSON-RPC."""

        async def endpoint(request: Request) -> Response:
            return await self._traced(
                request, lambda r: self._call(r, TransportProtocol.HTTP_JSON, dispatch)
            )

        return endpoint

    async def card(self, request: Request) -> Response:
        return await self._traced(request, self._card)

    async def _call(
        self, request: Request, binding: TransportProtocol, dispatch: Endpoint
    ) -> Response:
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
        limited = await self._limit(request, principal, agent.manifest.alias)
        if isinstance(limited, Response):
            return limited
        lease_id = limited

        async def release() -> None:
            if lease_id is None:
                return
            with anyio.CancelScope(shield=True):
                try:
                    await self.admission.release(lease_id)
                except AdmissionUnavailable:
                    # The lease expires on its own (admission_lease_seconds).
                    log.warning("could not release an admission lease")

        request.state.principal, request.state.agent = principal, agent
        request.state.binding = binding.value
        try:
            refused = await self._identify(request, principal, agent)
            if refused is not None:
                await release()
                return refused
            response = await dispatch(request)
        except BaseException:
            await release()
            raise
        return _AfterResponse(response, release) if lease_id is not None else response

    async def _identify(
        self, request: Request, principal: Principal, agent: ResolvedAgent
    ) -> Response | None:
        """The user's token and signed limits for this call (ADR 0015), or a refusal: never a
        call without them. Runs for every method, follow-ups on a task included."""
        chain: Chain = request.state.chain
        try:
            request.state.identity_headers = await self.user_identity.headers(
                principal,
                getattr(request.state, "user_token", None),
                agent.manifest,
                chain_root=chain.root,
                chain_expires=chain.expires,
            )
        except IdentityError as e:
            self.audit(
                AuditEvent(
                    event="identity.unavailable",
                    decision="error",
                    reason=e.code,
                    alias=agent.manifest.alias,
                    request_id=request.state.request_id,
                    root_id=chain.root,
                    depth=chain.depth,
                ).with_principal(principal)
            )
            return JSONResponse({"error": "user_token_unavailable"}, status_code=503)
        return None

    async def _limit(
        self, request: Request, principal: Principal, alias: str
    ) -> str | Response | None:
        """Admission (BUD-001/002, DLG-002): debit every limit that applies, or refuse with
        429 and ``Retry-After``. Returns the lease ID to release when the call ends."""
        chain: Chain | None = getattr(request.state, "chain", None)
        scopes = self.limits.scopes(
            principal.key,
            alias,
            chain.root if chain is not None else None,
            chain.depth if chain is not None else 0,
            chain.expires if chain is not None else 0.0,
        )
        if not scopes:
            return None
        lease_id = uuid.uuid4().hex if any(s.concurrency is not None for s in scopes) else None
        event = AuditEvent(
            event="access.limited",
            decision="deny",
            alias=alias,
            request_id=request.state.request_id,
            root_id=chain.root if chain is not None else None,
            depth=chain.depth if chain is not None else None,
        ).with_principal(principal)
        try:
            refusal: Refusal | None = await self.admission.admit(
                scopes, lease_id=lease_id, lease_ttl=self.limits.lease_seconds
            )
        except AdmissionUnavailable:
            event.event, event.decision, event.reason = (
                "admission.unavailable",
                "error",
                "store_unavailable",
            )
            self.audit(event)
            return JSONResponse({"error": "admission_unavailable"}, status_code=503)
        if refusal is None:
            return lease_id
        event.reason = f"{refusal.scope} {refusal.limit}"
        event.policy_id = f"a2agw.limit.{refusal.kind}"
        self.audit(event)
        return JSONResponse(
            {"error": _LIMIT_ERRORS[refusal.kind], "scope": refusal.scope},
            status_code=429,
            headers={"Retry-After": str(max(1, math.ceil(refusal.retry_after_seconds)))},
        )

    async def _card(self, request: Request) -> Response:
        admitted = await self._admit(request, "agent.discover")
        if isinstance(admitted, Response):
            return admitted
        _, agent = admitted
        return JSONResponse(agent_card_to_dict(agent.card), headers={"Cache-Control": "no-store"})

    async def list_agents(self, request: Request) -> Response:
        """Agents the caller may discover, with what they can do (REG-005). Answered from the
        verified cards of the loaded registry: no agent and no database is asked. An agent
        without a verified card for its current manifest is left out (REG-009)."""
        request_id = uuid.uuid4().hex
        principal = await self.authenticate(request, request_id)
        if isinstance(principal, Response):
            return principal
        registry = self.catalog.registry  # one snapshot, also if it is replaced meanwhile
        items: list[dict[str, Any]] = []
        for alias, manifest in sorted(registry.agents.items()):
            entry = registry.cards.get(alias)
            if entry is None or entry.status != "verified" or manifest.state != "approved":
                continue
            if not (await self._decide(principal, "agent.discover", alias, request_id)).allow:
                continue
            items.append(
                {
                    "alias": alias,
                    "name": manifest.name,
                    "card_url": self.catalog.gateway_url(alias) + AGENT_CARD_WELL_KNOWN_PATH,
                    "description": entry.description,
                    "skills": [
                        {
                            "id": s.id,
                            "name": s.name,
                            "description": s.description,
                            "tags": list(s.tags),
                        }
                        for s in entry.skills
                    ],
                }
            )
        return JSONResponse({"agents": items})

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
            *self._rest_routes(),
        ]

    def _rest_routes(self) -> list[Route]:
        """HTTP+JSON binding of A2A 1.0 (PROTO-006). Written out instead of using the SDK's
        ``create_rest_routes``, which also mounts every route under ``/{tenant}``."""
        r = self.rest
        push = "/tasks/{id}/pushNotificationConfigs"
        table: list[tuple[str, str, Endpoint]] = [
            ("POST", "/message:send", r.on_message_send),
            ("POST", "/message:stream", r.on_message_send_stream),
            ("POST", "/tasks/{id}:cancel", r.on_cancel_task),
            ("GET", "/tasks/{id}:subscribe", r.on_subscribe_to_task),
            ("POST", "/tasks/{id}:subscribe", r.on_subscribe_to_task),
            ("GET", "/tasks/{id}", r.on_get_task),
            ("GET", "/tasks", r.list_tasks),
            # Refused by the handler (PROTO-003), with the error the specification names.
            ("POST", push, r.set_push_notification),
            ("GET", push, r.list_push_notifications),
            ("GET", push + "/{push_id}", r.get_push_notification),
            ("DELETE", push + "/{push_id}", r.delete_push_notification),
            ("GET", "/extendedAgentCard", r.handle_authenticated_agent_card),
        ]
        return [
            Route("/agents/{alias}" + path, self._rest(dispatch), methods=[method])
            for method, path, dispatch in table
        ]
