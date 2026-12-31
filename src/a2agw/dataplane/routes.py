"""HTTP endpoints: per-agent card, JSON-RPC and HTTP+JSON (D1, D12), agent listing, health.

Order on every agent endpoint: authenticate (401) → for an agent that calls on for its user, the
task grant it holds (403, ADR 0016) → policy (unknown and denied are both 404, AUZ-001) → task
path (404) → delegation chain for calls (400/403, DLG-001) → resolve the pinned card (503 if
unavailable) → request size (413, PROTO-005) → a2a-sdk dispatcher.
"""

from __future__ import annotations

import json
import logging
import math
import uuid
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import Any, cast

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
    STATE_HELD,
    STATE_OUTBOUND,
    STATE_PERMISSIONS,
    STATE_PRINCIPAL,
    STATE_REQUEST_ID,
)
from a2agw.identity.on_behalf_of import IdentityError, UserIdentity
from a2agw.identity.principal import Principal
from a2agw.identity.tokens import AuthError, EntraTokenVerifier
from a2agw.policy.pdp import AccessPolicy, Action, Decision, policy_input, registry_data
from a2agw.registry.manifests import AgentManifest, CallerManifest, Registry
from a2agw.taskgrants import service as taskgrants
from a2agw.taskgrants.service import GrantError, Held, TaskGrants

log = logging.getLogger(__name__)

# Never handed to the handler, the policy input or the audit (IDN-004, SEC-001).
_STRIPPED_HEADERS = frozenset({"authorization", "cookie", "proxy-authorization"})

SUSPENDED = "a2agw.suspended"
GRANTS_ROLE = "A2a.Grants"
"""App role of the MCP gateway: it may ask whether a tool call is covered (ADR 0016)."""
GRANT_STATUS_ROLE = "A2a.GrantStatus"
"""App role of the Model Gateway: it may ask whether a grant is still valid (ADR 0018)."""
MAX_CONTROL_BYTES = 64 * 1024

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
                STATE_HELD: getattr(request.state, "held", None),
                STATE_PERMISSIONS: getattr(request.state, "permissions", None),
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
    task_grants: TaskGrants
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
        held = await self._held(request, principal, alias, request_id)
        if isinstance(held, Response):
            return held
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
        off_path = self._check_path(principal, held, alias, action)
        if off_path is not None:
            return self._grant_denied(off_path, principal, request_id, alias, held)
        manifest = self.catalog.registry.agents.get(alias)
        if held is not None and manifest is not None and not manifest.requires_grant:
            held = None  # an ordinary single-hop call; the grant plays no part in it
        request.state.held = held
        if action == "agent.call":
            chain = self._chain(request, principal, alias, request_id, held)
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

    # ---- task grants (ADR 0016) ----------------------------------------------------------

    def _caller(self, principal: Principal) -> CallerManifest | None:
        return self.catalog.registry.callers.get(principal.caller) if principal.caller else None

    def _continues_task(self, principal: Principal) -> bool:
        """An agent calling on for its user: nothing it does is outside a task."""
        caller = self._caller(principal)
        return caller is not None and caller.delegated_agent

    async def _held(
        self, request: Request, principal: Principal, alias: str | None, request_id: str
    ) -> Held | Response | None:
        """The grant the caller sent, checked. An agent that calls on for its user must have one,
        before anything is looked up for it; for others it is optional here."""
        values = request.headers.getlist(taskgrants.HEADER)
        if not values and not self._continues_task(principal):
            return None
        try:
            if len(values) > 1:
                raise GrantError("grant_invalid", reason="repeated")
            asked = request.headers.get(taskgrants.PERMISSIONS_HEADER)
            request.state.permissions = None if asked is None else frozenset(asked.split())
            return await self.task_grants.present(principal, values[0] if values else None)
        except GrantError as e:
            return self._grant_denied(e, principal, request_id, alias)

    def _check_path(
        self, principal: Principal, held: Held | None, alias: str, action: Action
    ) -> GrantError | None:
        """After the policy: is ``alias`` on a path of this task?"""
        manifest = self.catalog.registry.agents.get(alias)
        if manifest is None:
            return GrantError("path_not_allowed", 404)
        if not manifest.requires_grant and not self._continues_task(principal):
            return None
        if self._reachable(principal, held, manifest):
            if held is None and action == "agent.call":
                return GrantError("grant_required")
            return None
        return GrantError("path_not_allowed", 404)

    def _reachable(self, principal: Principal, held: Held | None, manifest: AgentManifest) -> bool:
        if not manifest.requires_grant:
            return not self._continues_task(principal)
        if held is not None:
            return bool(self.task_grants.reach(held, principal, manifest.alias))
        return bool(self.task_grants.startable(principal, manifest.alias))

    def _grant_denied(
        self,
        error: GrantError,
        principal: Principal,
        request_id: str,
        alias: str | None = None,
        held: Held | None = None,
        event: str = "grant.denied",
    ) -> Response:
        audit = AuditEvent(
            event=event,
            decision="error" if error.status == 503 else "deny",
            reason=error.code,
            policy_id="a2agw.task_grant",
            alias=alias,
            request_id=request_id,
            detail={k: v for k, v in error.detail.items() if k != "candidates"} or None,
        ).with_principal(principal)
        if held is not None:
            view = held.audit()
            audit.root_id, audit.grant, audit.task = held.root_id, view["grant"], view["task"]
            audit.policy_version, audit.resource = view["policy_version"], view["resource"]
        self.audit(audit)
        if error.status == 404:
            return _not_found()
        # What the caller can act on; the finer reason of a refusal stays in the audit.
        shown = error.detail if error.status in (400, 409, 429) else {}
        return JSONResponse({"error": error.code, **shown}, status_code=error.status)

    async def _control(
        self, request: Request, event: str
    ) -> tuple[Principal, str, dict[str, Any]] | Response:
        """Authenticate and read a small JSON object."""
        request_id = uuid.uuid4().hex
        request.state.request_id = request_id
        principal = await self.authenticate(request, request_id)
        if isinstance(principal, Response):
            return principal
        try:
            await _read_body(request, MAX_CONTROL_BYTES)
            body: Any = json.loads(await request.body() or b"{}")
            if not isinstance(body, dict):
                raise ValueError
        except _TooLarge:
            return JSONResponse({"error": "request_too_large"}, status_code=413)
        except ValueError:
            return self._grant_denied(
                GrantError("invalid_request", 400), principal, request_id, event=event
            )
        return principal, request_id, cast(dict[str, Any], body)

    async def start_task(self, request: Request) -> Response:
        """``POST /v1/task-requests``: a user's authenticated request becomes a root grant."""
        read = await self._control(request, "task.denied")
        if isinstance(read, Response):
            return read
        principal, request_id, body = read
        limited = await self._limit(request, principal, "v1/task-requests")
        if isinstance(limited, Response):
            return limited
        try:
            started = await self.task_grants.start(principal, body)
        except GrantError as e:
            return self._grant_denied(e, principal, request_id, event="task.denied")
        finally:
            if limited is not None:
                with anyio.CancelScope(shield=True):
                    try:
                        await self.admission.release(limited)
                    except AdmissionUnavailable:
                        log.warning("could not release an admission lease")
        resource = started["resource"]
        self.audit(
            AuditEvent(
                event="task.authorized",
                decision="allow",
                policy_id="a2agw.task_policy",
                request_id=request_id,
                root_id=started["root_id"],
                grant=started["grant_id"],
                task=started["task"],
                policy_version=started["policy_version"],
                resource=f"{resource['type']}/{resource['id']}",
                detail={"permissions": started["permissions"]},
            ).with_principal(principal)
        )
        return JSONResponse(started, status_code=201, headers={"Cache-Control": "no-store"})

    async def end_task(self, request: Request) -> Response:
        """``DELETE /v1/task-requests/{id}``: the user ends their own task, all branches."""
        request_id = uuid.uuid4().hex
        principal = await self.authenticate(request, request_id)
        if isinstance(principal, Response):
            return principal
        root_id = request.path_params["id"]
        try:
            if principal.kind != "agent_for_user" or self._continues_task(principal):
                raise GrantError("not_found", 404)
            ended = await self.task_grants.revoke(
                root_id, actor=principal.key, reason="ended by the user", owner=principal
            )
        except GrantError as e:
            return self._grant_denied(e, principal, request_id, event="grant.revoke")
        self.audit(
            AuditEvent(
                event="grant.revoke",
                decision="allow",
                request_id=request_id,
                root_id=root_id,
                detail={"ended": len(ended)},
            ).with_principal(principal)
        )
        return JSONResponse({"ended": len(ended)})

    async def authorize_tool(self, request: Request) -> Response:
        """``POST /v1/grants/authorize``: the MCP gateway asks before every tool call. Only it may
        ask, as itself. The answer is about this moment and must not be cached."""
        return await self._ask_grant(
            request,
            "grant.tool",
            GRANTS_ROLE,
            self.task_grants.tool_call,
            ("root_id", "grant", "task", "policy_version", "resource"),
        )

    async def grant_status(self, request: Request) -> Response:
        """``POST /v1/grants/status``: the Model Gateway asks before every model call (ADR 0018).
        Its role opens nothing else. It is told whose grant it is, to compare with its caller."""
        return await self._ask_grant(
            request,
            "grant.status",
            GRANT_STATUS_ROLE,
            self.task_grants.status,
            ("root_id", "grant", "task", "holder", "user_id", "tenant_id"),
        )

    async def _ask_grant(
        self,
        request: Request,
        name: str,
        role: str,
        ask: Callable[[dict[str, Any]], Awaitable[dict[str, Any]]],
        shown: tuple[str, ...],
    ) -> Response:
        read = await self._control(request, name)
        if isinstance(read, Response):
            return read
        principal, request_id, body = read
        try:
            if (
                principal.kind != "agent"
                or principal.caller is None
                or principal.caller in self.catalog.registry.suspended.callers
                or role not in principal.roles
            ):
                raise GrantError("forbidden", reason="role")
            view = await ask(body)
        except GrantError as e:
            return self._grant_denied(e, principal, request_id, event=name)
        event = AuditEvent(
            event=name,
            decision="allow",
            policy_id="a2agw.task_grant",
            request_id=request_id,
            root_id=view["root_id"],
            depth=view["depth"],
            task=view["task"],
            policy_version=view["policy_version"],
            resource=view["resource"],
            grant=view["grant"],
            holder=view["holder"],
            tool=body.get("tool") if name == "grant.tool" else None,
        ).with_principal(principal)
        event.user_id, event.tenant_id = view["user_id"], view["tenant_id"]
        self.audit(event)
        return JSONResponse(
            {k: view[k] for k in shown},
            headers={"Cache-Control": "no-store"},
        )

    def _chain(
        self,
        request: Request,
        principal: Principal,
        alias: str,
        request_id: str,
        held: Held | None = None,
    ) -> Chain | Response:
        """Delegation chain for a call to ``alias`` (DLG-001), checked after the policy so
        that unknown agents still look the same as forbidden ones."""
        caller_agent: str | None = None
        if principal.kind != "user" and principal.caller is not None:
            manifest = self.catalog.registry.callers.get(principal.caller)
            caller_agent = manifest.agent if manifest is not None else None
        value = request.headers.get(delegation.HEADER)
        result = delegation.extend(
            self.signer,
            value,
            caller_agent=caller_agent,
            target=alias,
            max_depth=self.max_delegation_depth,
            # The chain of a task has the task's root and never outlives its grant.
            start=Chain(held.root_id, (), held.expires_at) if held is not None else None,
        )
        if held is not None and isinstance(result, Chain):
            if held.path and value is None:
                result = Rejection("invalid_delegation_chain", "missing", 400)
            elif (result.root, result.path) != (held.root_id, (*held.path, alias)):
                result = Rejection("invalid_delegation_chain", "grant_mismatch", 400)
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
        held = await self._held(request, principal, None, request_id)
        if isinstance(held, Response):
            return held
        registry = self.catalog.registry  # one snapshot, also if it is replaced meanwhile
        items: list[dict[str, Any]] = []
        for alias, manifest in sorted(registry.agents.items()):
            entry = registry.cards.get(alias)
            if entry is None or entry.status != "verified" or manifest.state != "approved":
                continue
            if not (await self._decide(principal, "agent.discover", alias, request_id)).allow:
                continue
            if not self._reachable(principal, held, manifest):
                continue
            tasks = (
                [
                    {
                        "task": p.task,
                        "description": p.description,
                        "resource_type": p.resource_type,
                    }
                    for p in self.task_grants.startable(principal, alias)
                ]
                if manifest.requires_grant and held is None
                else []
            )
            items.append(
                {
                    # Agents that work only on an authorized task (ADR 0016).
                    **({"tasks": tasks} if tasks else {}),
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
            Route("/v1/task-requests", self.start_task, methods=["POST"]),
            Route("/v1/task-requests/{id}", self.end_task, methods=["DELETE"]),
            Route("/v1/grants/authorize", self.authorize_tool, methods=["POST"]),
            Route("/v1/grants/status", self.grant_status, methods=["POST"]),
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
