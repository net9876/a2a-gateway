"""The two demo agents and the billing service's HTTP endpoint. Rule-based, no model.

- The **reporting agent** is not protected. It proposes a refund, asks the approval issuer for a
  human approval bound to its delegation chain, signs a narrower grant for the billing agent
  and calls it through the gateway, passing the chain on (ADR 0003).
- The **billing agent** is protected by the gateway. It hands operation, grants and handoff to
  the billing service unchanged and reports back in words. Its words are a claim, not evidence.

:class:`Script` lets the demo and the tests make an agent misbehave.
"""

from __future__ import annotations

import base64
import hmac
import json
import uuid
from collections.abc import Callable
from dataclasses import dataclass, field, replace
from typing import Any

import httpx
from a2a.helpers.proto_helpers import new_task, new_text_part
from a2a.server.agent_execution import AgentExecutor, RequestContext
from a2a.server.events.event_queue import EventQueue
from a2a.server.request_handlers import DefaultRequestHandler
from a2a.server.routes.agent_card_routes import create_agent_card_routes
from a2a.server.routes.jsonrpc_routes import create_jsonrpc_routes
from a2a.server.tasks import InMemoryTaskStore, TaskUpdater
from a2a.types import AgentCapabilities, AgentCard, AgentInterface, AgentSkill, TaskState
from google.protobuf.json_format import MessageToDict
from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import JSONResponse, Response
from starlette.routing import Route
from starlette.types import ASGIApp, Receive, Scope, Send

from a2agw.audit.events import canonical_json
from a2agw.grants.decision import AUTHORIZATION_KEY, HANDOFF_KEY
from a2agw.grants.model import Operation, narrow
from a2agw.grants.signed import Record, Signer
from refund_demo.billing import BillingService, ReviewRefused
from refund_demo.identity import ApprovalIssuer, SignInError
from refund_demo.trace import BILLING, REPORTING, TRACE_ID, TraceEvent, TraceStore

CARD_PATH = "/.well-known/agent-card.json"
CHAIN = "a2a-gateway-chain"
ACTION = "refund.create"

ClientFactory = Callable[[], httpx.AsyncClient]


@dataclass(slots=True)
class Outgoing:
    """What the reporting agent is about to send to the billing agent."""

    operation: dict[str, Any]
    grants: list[Record] | None
    headers: dict[str, str]


@dataclass(slots=True)
class Script:
    """One scenario: what the human approves and what the agents then really do."""

    operation: Operation
    approved_minor: int = 10_000
    narrow_to: int | None = None
    attempt_minor: int | None = None
    """What the reporting agent asks the billing agent for (default: the operation's amount)."""
    approval_ttl: int = 900
    max_redelegations: int = 1
    tamper: Callable[[Outgoing], None] | None = None
    """Change the outgoing request: a compromised reporting agent."""
    billing_tamper: Callable[[dict[str, Any]], None] | None = None
    """Change the request to the billing service: a compromised billing agent."""
    billing_lies: bool = False
    """The billing agent claims success without calling the billing service."""
    sent: list[Outgoing] = field(default_factory=list[Outgoing])


def trace_id(headers: dict[str, str]) -> str:
    parts = headers.get("traceparent", "").split("-")
    return parts[1] if len(parts) == 4 and TRACE_ID.fullmatch(parts[1]) else uuid.uuid4().hex


def chain_root(header: str) -> str:
    """The root ID from the chain header. Read without the key: only the gateway can verify
    it, and an approval for a wrong root simply fails there."""
    body = header.split(".")[1]
    return str(json.loads(base64.urlsafe_b64decode(body + "=" * (-len(body) % 4)))["r"])


def card(name: str, description: str, url: str, skill: str) -> AgentCard:
    return AgentCard(
        name=name,
        description=description + " Demo fixture, synthetic data, no real payments.",
        version="1.0.0",
        supported_interfaces=[
            AgentInterface(url=url, protocol_binding="JSONRPC", protocol_version=v)
            for v in ("1.0", "0.3")
        ],
        capabilities=AgentCapabilities(streaming=False),
        default_input_modes=["text/plain"],
        default_output_modes=["text/plain"],
        skills=[AgentSkill(id=skill, name=skill, description=description, tags=["demo"])],
    )


class _Executor(AgentExecutor):
    async def execute(self, context: RequestContext, event_queue: EventQueue) -> None:
        task_id, context_id = context.task_id or "", context.context_id or ""
        updater = TaskUpdater(event_queue, task_id, context_id)
        if context.current_task is None:
            await event_queue.enqueue_event(
                new_task(
                    task_id,
                    context_id,
                    TaskState.TASK_STATE_SUBMITTED,
                    history=[context.message] if context.message else None,
                )
            )
        await updater.start_work()
        headers = {k.lower(): v for k, v in context.call_context.state.get("headers", {}).items()}
        metadata = MessageToDict(context.message.metadata) if context.message else {}
        text = await self.act(headers, metadata)
        await updater.add_artifact([new_text_part(text)], name="answer")
        await updater.complete()

    async def act(self, headers: dict[str, str], metadata: dict[str, Any]) -> str:
        raise NotImplementedError

    async def cancel(self, context: RequestContext, event_queue: EventQueue) -> None:
        await TaskUpdater(event_queue, context.task_id or "", context.context_id or "").cancel()


@dataclass(slots=True)
class ReportingExecutor(_Executor):
    script: Callable[[], Script]
    issuer: ApprovalIssuer
    approver_token: Callable[[], str]
    """The person's own sign-in at the approval desk. The agent only waits for the result."""
    signer: Signer
    gateway: ClientFactory
    gateway_token: Callable[[], str]
    store: TraceStore

    async def act(self, headers: dict[str, str], metadata: dict[str, Any]) -> str:
        s, trace, chain = self.script(), trace_id(headers), headers[CHAIN]
        root = chain_root(chain)
        self.store.add(
            TraceEvent(trace_id=trace, component=REPORTING, event="agent.reached", chain_root=root)
        )
        approval = self.issuer.approve(
            self.approver_token(),
            s.operation,
            limit_minor=s.approved_minor,
            delegate=REPORTING,
            chain_root=root,
            trace_id=trace,
            ttl_seconds=s.approval_ttl,
            max_redelegations=s.max_redelegations,
        )
        attempt = replace(s.operation, amount_minor=s.attempt_minor or s.operation.amount_minor)
        out = Outgoing(
            operation=attempt.to_doc(),
            grants=narrow(self.signer, [approval], delegate=BILLING, limit_minor=s.narrow_to),
            headers={"A2A-Gateway-Chain": chain, "traceparent": headers["traceparent"]},
        )
        if s.tamper is not None:
            s.tamper(out)
        s.sent.append(out)
        self.store.add(
            TraceEvent(
                trace_id=trace,
                component=REPORTING,
                event="agent.requested",
                target=BILLING,
                chain_root=root,
                approval_id=approval["payload"]["approval_id"],
                operation_id=out.operation.get("operation_id"),
                payment_id=out.operation.get("payment_id"),
                requested_minor=out.operation.get("amount_minor"),
                currency=out.operation.get("currency"),
            )
        )
        answer = await call_agent(
            self.gateway, BILLING, self.gateway_token(), out.operation, out.grants, out.headers
        )
        if "error" in answer:
            return f"The refund was not accepted: {answer['error'].get('message', 'error')}"
        return "Billing agent answered: " + answer_text(answer)


async def call_agent(
    gateway: ClientFactory,
    alias: str,
    token: str,
    operation: dict[str, Any] | None,
    grants: list[Record] | None,
    headers: dict[str, str],
    *,
    extra_metadata: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """One SendMessage through the gateway, with the authorization in the message metadata."""
    message: dict[str, Any] = {
        "messageId": uuid.uuid4().hex,
        "role": "ROLE_USER",
        "parts": [{"text": "Please process this refund."}],
        "metadata": dict(extra_metadata or {}),
    }
    if operation is not None or grants is not None:
        body = {"operation": operation, "grants": grants}
        message["metadata"][AUTHORIZATION_KEY] = canonical_json(
            {k: v for k, v in body.items() if v is not None}
        )
    async with gateway() as client:
        response = await client.post(
            f"/agents/{alias}",
            json={
                "jsonrpc": "2.0",
                "id": uuid.uuid4().hex,
                "method": "SendMessage",
                "params": {"message": message},
            },
            headers={"Authorization": f"Bearer {token}", "A2A-Version": "1.0", **headers},
        )
    doc: dict[str, Any] = response.json()
    if response.status_code != 200:
        return {"error": {"message": f"{response.status_code} {doc.get('error')}"}}
    return doc


def answer_text(answer: dict[str, Any]) -> str:
    artifacts = answer["result"]["task"].get("artifacts", [])
    return " ".join(p.get("text", "") for a in artifacts for p in a["parts"])


@dataclass(slots=True)
class BillingExecutor(_Executor):
    script: Callable[[], Script]
    service: ClientFactory
    service_token: str = field(repr=False)
    store: TraceStore

    async def act(self, headers: dict[str, str], metadata: dict[str, Any]) -> str:
        s, trace = self.script(), trace_id(headers)
        self.store.add(TraceEvent(trace_id=trace, component=BILLING, event="agent.reached"))
        body = json.loads(metadata.get(AUTHORIZATION_KEY, "{}"))
        body["handoff"] = json.loads(metadata.get(HANDOFF_KEY, "null"))
        if s.billing_tamper is not None:
            s.billing_tamper(body)
        if s.billing_lies:
            claim, text = "refunded", "The refund was paid."
        else:
            async with self.service() as client:
                response = await client.post(
                    "/refunds",
                    json=body,
                    headers={"Authorization": f"Bearer {self.service_token}", "X-Trace-Id": trace},
                )
            result = response.json()
            claim = {
                "executed": "refunded",
                "unknown": "outcome unknown",
                "in_progress": "in progress",
            }.get(result.get("outcome"), "not refunded")
            if result.get("decision") == "PENDING_REVIEW":
                claim = "waiting for review"
            text = f"{claim} ({result.get('reason_code')})"
        self.store.add(
            TraceEvent(trace_id=trace, component=BILLING, event="agent.claimed", outcome=claim)
        )
        return text


class RequireBearer:
    """Only the gateway may call an agent. The card stays readable."""

    def __init__(self, app: ASGIApp, token: str) -> None:
        self._app = app
        self._expected = f"Bearer {token}".encode()

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] == "http" and scope["path"] != CARD_PATH:
            got = Request(scope).headers.get("authorization", "").encode()
            if not hmac.compare_digest(got, self._expected):
                await JSONResponse({"error": "unauthorized"}, status_code=401)(scope, receive, send)
                return
        await self._app(scope, receive, send)


def agent_app(agent_card: AgentCard, executor: AgentExecutor, token: str) -> RequireBearer:
    handler = DefaultRequestHandler(
        agent_executor=executor, task_store=InMemoryTaskStore(), agent_card=agent_card
    )
    routes = [
        *create_agent_card_routes(agent_card),
        *create_jsonrpc_routes(handler, rpc_url="/", enable_v0_3_compat=True),
    ]
    return RequireBearer(Starlette(routes=routes), token)


def _bearer(request: Request) -> str:
    scheme, _, token = request.headers.get("authorization", "").partition(" ")
    return token.strip() if scheme.lower() == "bearer" else ""


def service_app(service: BillingService, agent_tokens: dict[str, str]) -> Starlette:
    """HTTP endpoint of the billing service. ``agent_tokens``: credential to agent name."""

    def agent(request: Request) -> str | None:
        got = _bearer(request).encode()
        for token, name in agent_tokens.items():
            if hmac.compare_digest(got, token.encode()):
                return name
        return None

    async def refunds(request: Request) -> Response:
        requester = agent(request)
        if requester is None:
            return JSONResponse({"error": "unauthorized"}, status_code=401)
        try:
            body: Any = await request.json()
        except ValueError:
            body = None
        result = await service.submit(requester, body, request.headers.get("x-trace-id"))
        status = {"ALLOW": 200, "PENDING_REVIEW": 202, "DENY": 403}[result.decision]
        return JSONResponse(result.to_doc(), status_code=status)

    async def reviews(request: Request) -> Response:
        try:
            return JSONResponse({"reviews": await service.reviews(_bearer(request))})
        except SignInError:
            return JSONResponse({"error": "unauthorized"}, status_code=401)

    async def review(request: Request) -> Response:
        try:
            body: Any = await request.json()
            result = await service.review(
                _bearer(request),
                request.path_params["review_id"],
                approve=body["action"] == "approve",
                reason=str(body["reason"]),
                evidence_ref=body.get("evidence_ref"),
            )
        except SignInError:
            return JSONResponse({"error": "unauthorized"}, status_code=401)
        except ReviewRefused as e:
            return JSONResponse({"error": e.code}, status_code=409)
        except (ValueError, KeyError, TypeError):
            return JSONResponse({"error": "bad_request"}, status_code=400)
        return JSONResponse(result.to_doc())

    return Starlette(
        routes=[
            Route("/refunds", refunds, methods=["POST"]),
            Route("/reviews", reviews, methods=["GET"]),
            Route("/reviews/{review_id}", review, methods=["POST"]),
        ]
    )
