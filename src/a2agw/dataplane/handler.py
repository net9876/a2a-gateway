"""Routing request handler: the gateway's implementation of the a2a-sdk ``RequestHandler``.

The SDK dispatcher has already parsed the request (1.0 or 0.3) into 1.0 types and will
serialize the answer back into the caller's version (ADR 0001). This handler enforces task
and context ownership (TSK-002/003), calls the downstream agent with the gateway's own client
(IDN-003), records ownership of what comes back (TSK-001) and writes one audit event per call
(AUD-001). Non-streaming downstream calls have a deadline; streams have an idle timeout
between events (PROTO-005).
"""

from __future__ import annotations

import base64
import binascii
import logging
import time
from collections.abc import AsyncGenerator, AsyncIterator, Awaitable, Callable
from dataclasses import dataclass, field
from typing import cast

import anyio
import anyio.to_thread
from a2a.client import ClientCallContext
from a2a.client.errors import A2AClientError, A2AClientTimeoutError
from a2a.server.context import ServerCallContext
from a2a.server.events.event_queue import Event
from a2a.server.request_handlers import RequestHandler
from a2a.types import (
    AgentCard,
    CancelTaskRequest,
    DeleteTaskPushNotificationConfigRequest,
    ExtendedAgentCardNotConfiguredError,
    GetExtendedAgentCardRequest,
    GetTaskPushNotificationConfigRequest,
    GetTaskRequest,
    InternalError,
    InvalidAgentResponseError,
    InvalidParamsError,
    InvalidRequestError,
    ListTaskPushNotificationConfigsRequest,
    ListTaskPushNotificationConfigsResponse,
    ListTasksRequest,
    ListTasksResponse,
    Message,
    PushNotificationNotSupportedError,
    SendMessageRequest,
    StreamResponse,
    SubscribeToTaskRequest,
    Task,
    TaskArtifactUpdateEvent,
    TaskNotFoundError,
    TaskPushNotificationConfig,
    TaskStatusUpdateEvent,
    UnsupportedOperationError,
)
from a2a.utils.constants import (
    DEFAULT_LIST_TASKS_PAGE_SIZE,
    MAX_LIST_TASKS_PAGE_SIZE,
    PROTOCOL_VERSION_0_3,
    VERSION_HEADER,
)
from a2a.utils.errors import A2AError
from google.protobuf.json_format import MessageToDict
from google.protobuf.message import Message as ProtoMessage
from opentelemetry.trace import Span

from a2agw.audit.events import AuditEvent, AuditSink
from a2agw.dataplane import dlp, tracing
from a2agw.dataplane.delegation import Chain
from a2agw.dataplane.downstream import ResolvedAgent
from a2agw.grants.decision import AUTHORIZATION_KEY, HANDOFF_KEY
from a2agw.grants.enforce import DecisionView, GrantEnforcer, GrantRefused, unavailable
from a2agw.identity.principal import Principal
from a2agw.registry.manifests import AgentManifest
from a2agw.taskgrants.service import GrantError, Held, TaskGrants
from a2agw.tasks.ownership import Owner, OwnershipStore, may_use_context, owns_task

log = logging.getLogger(__name__)

STATE_PRINCIPAL = "a2agw.principal"
STATE_AGENT = "a2agw.agent"
STATE_REQUEST_ID = "a2agw.request_id"
STATE_BINDING = "a2agw.binding"
STATE_CHAIN = "a2agw.chain"
STATE_OUTBOUND = "a2agw.outbound_headers"
"""Extra headers for the downstream call, set by the route (never caller headers)."""
STATE_HELD = "a2agw.task_grant"
"""The caller's grant, when the call belongs to an authorized task (ADR 0016)."""
STATE_PERMISSIONS = "a2agw.requested_permissions"
SCAN_INLINE_BYTES = 32 * 1024
"""Larger messages are scanned for secrets off the event loop (SEC-005)."""
LIST_FANOUT = 8
"""Concurrent GetTask calls to one agent while answering ListTasks."""


def _encode_page_token(offset: int) -> str:
    return base64.urlsafe_b64encode(f"o:{offset}".encode()).decode().rstrip("=")


def _decode_page_token(token: str) -> int:
    if not token:
        return 0
    try:
        raw = base64.urlsafe_b64decode(token + "=" * (-len(token) % 4)).decode()
        kind, _, value = raw.partition(":")
        offset = int(value)
    except (binascii.Error, UnicodeDecodeError, ValueError):
        raise InvalidParamsError(message="Invalid pageToken") from None
    if kind != "o" or offset < 0:
        raise InvalidParamsError(message="Invalid pageToken")
    return offset


@dataclass(slots=True)
class _Call:
    """Per-call audit bookkeeping and the downstream span (OBS-001)."""

    event: AuditEvent
    started: float
    span: Span
    trace_headers: dict[str, str]
    actions: dlp.DlpActions
    held: Held | None = None
    bound: set[str] = field(default_factory=set[str])
    request_scan: dlp.Scan = field(default_factory=dlp.Scan)
    response_scan: dlp.Scan = field(default_factory=dlp.Scan)

    def finish(self, sink: AuditSink, outcome: str, decision: str = "allow") -> None:
        self.event.outcome = outcome
        self.event.decision = decision  # type: ignore[assignment]
        self.event.duration_ms = round((time.perf_counter() - self.started) * 1000, 2)
        report = {
            direction: scan.report(action)
            for direction, scan, action in (
                ("request", self.request_scan, self.actions.request),
                ("response", self.response_scan, self.actions.response),
            )
            if scan.count
        }
        self.event.dlp = report or None
        tracing.end_downstream(self.span, outcome)
        sink(self.event)


class _DlpBlocked(Exception):
    def __init__(self, direction: str, scan: dlp.Scan) -> None:
        super().__init__(direction)
        self.direction = direction
        self.rules = ", ".join(scan.rules)

    def error(self) -> A2AError:
        if self.direction == "request":
            return InvalidRequestError(
                message=f"Blocked by data loss prevention ({self.rules}); not sent to the agent"
            )
        return InvalidAgentResponseError(
            message=f"Response withheld by data loss prevention ({self.rules}); the agent did run"
        )


def _not_found() -> TaskNotFoundError:
    return TaskNotFoundError(message="Task not found")


def _invalid_response() -> InvalidAgentResponseError:
    return InvalidAgentResponseError(message="The agent returned an invalid response")


def _downstream_failure() -> InternalError:
    return InternalError(message="The agent could not be reached")


_DEFAULT_DLP = dlp.DlpActions()


class RoutingRequestHandler(RequestHandler):
    def __init__(
        self,
        *,
        ownership: OwnershipStore,
        audit: AuditSink,
        request_timeout: float = 60.0,
        stream_idle_timeout: float = 300.0,
        enforcer: GrantEnforcer | None = None,
        dlp_actions: dlp.DlpActions = _DEFAULT_DLP,
        task_grants: TaskGrants | None = None,
    ) -> None:
        self._grants = task_grants
        self._dlp = dlp_actions
        self._enforcer = enforcer
        self._ownership = ownership
        self._audit = audit
        self._request_timeout = request_timeout
        self._stream_idle_timeout = stream_idle_timeout

    # ---- helpers -------------------------------------------------------------------------

    @staticmethod
    def _agent(context: ServerCallContext) -> ResolvedAgent:
        agent = context.state.get(STATE_AGENT)
        if not isinstance(agent, ResolvedAgent):  # the route guarantees it; fail closed
            raise InternalError(message="No agent resolved for this call")
        return agent

    def _client_context(
        self, context: ServerCallContext, call: _Call, *, stream: bool
    ) -> ClientCallContext:
        """Per-call options for the downstream client: the gateway's own headers (delegation
        chain, trace context) and, for a stream, a read timeout that is the idle limit
        between events (PROTO-005)."""
        headers: dict[str, str] = {}
        outbound = context.state.get(STATE_OUTBOUND)
        if isinstance(outbound, dict):
            headers.update(cast(dict[str, str], outbound))
        headers.update(call.trace_headers)
        return ClientCallContext(
            service_parameters=headers or None,
            timeout=self._stream_idle_timeout if stream else None,
        )

    async def _bounded[T](self, call: Awaitable[T]) -> T:
        """One non-streaming downstream call, within the request deadline (PROTO-005)."""
        with anyio.fail_after(self._request_timeout):
            return await call
        raise AssertionError("unreachable: fail_after raises TimeoutError")

    @staticmethod
    def _owner(context: ServerCallContext) -> tuple[Principal, Owner]:
        principal = context.state.get(STATE_PRINCIPAL)
        agent = context.state.get(STATE_AGENT)
        if not isinstance(principal, Principal) or not isinstance(agent, ResolvedAgent):
            raise InternalError(message="Unauthenticated call reached the handler")
        return principal, Owner(alias=agent.manifest.alias, owner_key=principal.key)

    def _start(self, context: ServerCallContext, method: str) -> _Call:
        principal = context.state.get(STATE_PRINCIPAL)
        agent = context.state.get(STATE_AGENT)
        headers = context.state.get("headers", {})
        inbound = headers.get(VERSION_HEADER) or headers.get(VERSION_HEADER.lower())
        event = AuditEvent(
            event="a2a.call",
            decision="allow",
            request_id=str(context.state.get(STATE_REQUEST_ID, "")),
            method=method,
            binding=context.state.get(STATE_BINDING),
            alias=agent.manifest.alias if isinstance(agent, ResolvedAgent) else None,
            inbound_version=str(inbound) if inbound else PROTOCOL_VERSION_0_3,
            outbound_version=agent.outbound_version if isinstance(agent, ResolvedAgent) else None,
        ).with_principal(principal if isinstance(principal, Principal) else None)
        chain = context.state.get(STATE_CHAIN)
        if isinstance(chain, Chain):
            event.root_id, event.depth = chain.root, chain.depth
        held = context.state.get(STATE_HELD)
        if isinstance(held, Held):
            view = held.audit()
            event.task, event.policy_version = view["task"], view["policy_version"]
            event.resource, event.grant = view["resource"], view["grant"]
        tracing.annotate(method=method)
        span, trace_headers = tracing.start_downstream(event.alias or "", method)
        return _Call(
            event=event,
            started=time.perf_counter(),
            span=span,
            trace_headers=trace_headers,
            held=held if isinstance(held, Held) else None,
            actions=self._actions(agent.manifest)
            if isinstance(agent, ResolvedAgent)
            else self._dlp,
        )

    def _actions(self, manifest: AgentManifest) -> dlp.DlpActions:
        return dlp.DlpActions(
            manifest.dlp_request or self._dlp.request, manifest.dlp_response or self._dlp.response
        )

    @staticmethod
    async def _scan(content: ProtoMessage, scan: Callable[[], dlp.Scan]) -> dlp.Scan:
        """Large content is scanned in a worker thread, so other calls keep moving."""
        if content.ByteSize() > SCAN_INLINE_BYTES:
            return await anyio.to_thread.run_sync(scan)
        return scan()

    async def _inspect_request(
        self, params: SendMessageRequest, context: ServerCallContext, call: _Call
    ) -> None:
        """Secrets and card numbers on the way to the agent (SEC-005)."""
        if call.actions.request == "off":
            return
        # The signed records a protected agent needs (ADR 0009) are the gateway's own format.
        protected = self._agent(context).manifest.protected is not None
        skip = (AUTHORIZATION_KEY, HANDOFF_KEY) if protected else ()
        call.request_scan.add(await self._scan(params, lambda: dlp.scan_request(params, skip)))
        if call.request_scan.count and call.actions.request == "block":
            raise _DlpBlocked("request", call.request_scan)

    async def _inspect_response(self, event: dlp.Response, call: _Call) -> None:
        """Secrets and card numbers on the way back; ``redact`` changes ``event`` in place."""
        if call.actions.response == "off":
            return
        redact = call.actions.response == "redact"
        found = await self._scan(event, lambda: dlp.scan_response(event, redact=redact))
        call.response_scan.add(found)
        if found.count and call.actions.response == "block":
            raise _DlpBlocked("response", found)

    async def _record(self, owner: Owner, task_id: str, context_id: str, call: _Call) -> None:
        if task_id and not await self._ownership.claim_task(task_id, owner, context_id):
            # The agent returned a task ID that belongs to another caller. Never show it.
            log.error("agent %s returned a task owned by another caller", owner.alias)
            raise _invalid_response()
        if context_id and not await self._ownership.claim_context(context_id, owner):
            log.error("agent %s returned a context owned by another caller", owner.alias)
            raise _invalid_response()
        if task_id and call.held is not None and task_id not in call.bound:
            await self._task_grants().bind_task(call.held, owner.alias, task_id)
            call.bound.add(task_id)

    def _task_grants(self) -> TaskGrants:
        if self._grants is None:
            raise GrantError("grants_unavailable", 503)
        return self._grants

    async def _owns(self, task_id: str, owner: Owner, call: _Call) -> bool:
        """TSK-002, and under a task grant also: opened with this very grant (ADR 0016)."""
        if not await owns_task(self._ownership, task_id, owner):
            return False
        return call.held is None or await self._task_grants().owns_task(
            call.held, owner.alias, task_id
        )

    async def _issue(
        self, params: SendMessageRequest, context: ServerCallContext, call: _Call
    ) -> None:
        """The grants for this hop, derived from the caller's; last step before the agent."""
        if call.held is None:
            return
        principal, _ = self._owner(context)
        issued = await self._task_grants().issue(
            call.held,
            principal,
            self._agent(context).manifest,
            message_id=params.message.message_id,
            message=MessageToDict(params.message),
            requested=context.state.get(STATE_PERMISSIONS),
        )
        outbound = cast(dict[str, str], context.state.get(STATE_OUTBOUND) or {})
        context.state[STATE_OUTBOUND] = {**outbound, **issued.headers}
        call.event.parent_grant, call.event.grant = call.held.grant_id, issued.a2a_id
        call.event.detail = {"mcp_grant": issued.mcp_id}

    async def _check_message(self, params: SendMessageRequest, owner: Owner, call: _Call) -> None:
        msg = params.message
        call.event.task_id = msg.task_id or None
        call.event.context_id = msg.context_id or None
        if params.configuration.HasField("task_push_notification_config"):
            # The agent would post task content to an address the caller chose (PROTO-003).
            raise PushNotificationNotSupportedError()
        if msg.task_id and not await self._owns(msg.task_id, owner, call):
            raise _not_found()
        if call.held is not None and msg.context_id and not msg.task_id:
            raise _not_found()  # a context may hold what another task was allowed to see
        if msg.context_id and not await may_use_context(self._ownership, msg.context_id, owner):
            raise _not_found()

    def _authorize(
        self, params: SendMessageRequest, context: ServerCallContext, call: _Call
    ) -> None:
        """Protected agents: a signed approval and grant for this call (GRT-002), checked last,
        right before the downstream call. Everything else passes through unchanged."""
        manifest = self._agent(context).manifest
        if manifest.protected is None:
            return
        chain = context.state.get(STATE_CHAIN)
        if self._enforcer is None or not isinstance(chain, Chain):
            raise unavailable()
        self._annotate(
            call.event,
            self._enforcer.check(params.message, manifest, chain, call.event.trace_id),
        )

    @staticmethod
    def _annotate(event: AuditEvent, view: DecisionView) -> None:
        event.policy_id, event.reason = "a2agw.grant", view.reason_code
        event.signed_decision = view.record
        if view.operation is not None:
            event.operation_id = view.operation.operation_id
            event.payment_id = view.operation.payment_id
            event.requested_minor = view.operation.amount_minor
            event.currency = view.operation.currency
        if view.approval is not None:
            event.approval_id = view.approval.approval_id
        if view.grant is not None:
            event.grant_ref = view.grant.leaf.ref
            event.limit_minor = view.grant.leaf.limit_minor

    def _fail(self, call: _Call, exc: BaseException) -> A2AError:
        """Finish the audit event and map the exception for the caller (PROTO-004)."""
        if isinstance(exc, PushNotificationNotSupportedError):
            call.finish(self._audit, "unsupported", "deny")
            return PushNotificationNotSupportedError()  # never an agent's own error text
        if isinstance(exc, TaskNotFoundError):
            call.finish(self._audit, "task_not_found", "deny")
            return exc
        if isinstance(exc, _DlpBlocked):
            call.event.policy_id = f"a2agw.dlp_{exc.direction}"
            call.finish(self._audit, "dlp_blocked", "deny")
            return exc.error()
        if isinstance(exc, GrantRefused):
            self._annotate(call.event, exc.view)
            call.finish(self._audit, "authorization_denied", "deny")
            return InvalidRequestError(message=f"authorization_denied: {exc.code}")
        if isinstance(exc, GrantError):
            call.event.policy_id, call.event.reason = "a2agw.task_grant", exc.code
            call.event.detail = exc.detail or None
            if exc.status == 503:
                call.finish(self._audit, "grants_unavailable", "error")
                return InternalError(message="Task grants cannot be checked right now")
            call.finish(self._audit, "authorization_denied", "deny")
            if exc.status == 404:
                return _not_found()
            return InvalidRequestError(message=f"authorization_denied: {exc.code}")
        if isinstance(exc, TimeoutError | A2AClientTimeoutError):
            call.finish(self._audit, "downstream_timeout", "error")
            return _downstream_failure()
        if isinstance(exc, A2AClientError) or not isinstance(exc, A2AError):
            if not isinstance(exc, A2AClientError):
                log.exception("downstream call failed")
            call.finish(self._audit, "downstream_unavailable", "error")
            return _downstream_failure()
        if call.actions.response != "off":  # an agent can put anything into its error (SEC-005)
            doc, found = dlp.redact_json({"message": exc.message, "data": exc.data}, "/error")
            if found.count:
                call.response_scan.add(found)
                if call.actions.response != "log":
                    exc = type(exc)(message=doc["message"], data=doc["data"])
        call.finish(self._audit, type(exc).__name__, "error")
        return exc

    # ---- messages ------------------------------------------------------------------------

    async def on_message_send(
        self, params: SendMessageRequest, context: ServerCallContext
    ) -> Task | Message:
        call = self._start(context, "SendMessage")
        try:
            _, owner = self._owner(context)
            await self._check_message(params, owner, call)
            await self._inspect_request(params, context, call)
            self._authorize(params, context, call)
            await self._issue(params, context, call)
            result: Task | Message | None = None
            client = self._agent(context).client
            options = self._client_context(context, call, stream=False)
            with anyio.fail_after(self._request_timeout):
                async for event in client.send_message(params, context=options):
                    if event.HasField("task"):
                        result = event.task
                        await self._record(owner, result.id, result.context_id, call)
                    elif event.HasField("message"):
                        result = event.message
                        await self._record(owner, result.task_id, result.context_id, call)
                    break
            if result is None:
                raise _invalid_response()
            await self._inspect_response(result, call)
        except Exception as exc:
            raise self._fail(call, exc) from None
        if isinstance(result, Task):
            call.event.task_id, call.event.context_id = result.id, result.context_id
        else:
            call.event.task_id = result.task_id or call.event.task_id
            call.event.context_id = result.context_id or call.event.context_id
        call.finish(self._audit, "ok")
        return result

    async def on_message_send_stream(
        self, params: SendMessageRequest, context: ServerCallContext
    ) -> AsyncGenerator[Event]:
        call = self._start(context, "SendStreamingMessage")
        try:
            _, owner = self._owner(context)
            await self._check_message(params, owner, call)
            await self._inspect_request(params, context, call)
            self._authorize(params, context, call)
            await self._issue(params, context, call)
        except Exception as exc:
            raise self._fail(call, exc) from None
        upstream = self._agent(context).stream_client.send_message(
            params, context=self._client_context(context, call, stream=True)
        )
        async for event in self._relay(upstream, owner, call):
            yield event

    async def on_subscribe_to_task(
        self, params: SubscribeToTaskRequest, context: ServerCallContext
    ) -> AsyncGenerator[Event]:
        call = self._start(context, "SubscribeToTask")
        call.event.task_id = params.id
        try:
            _, owner = self._owner(context)
            if not await self._owns(params.id, owner, call):
                raise _not_found()
        except Exception as exc:
            raise self._fail(call, exc) from None
        upstream = self._agent(context).stream_client.subscribe(
            params, context=self._client_context(context, call, stream=True)
        )
        async for event in self._relay(upstream, owner, call):
            yield event

    async def _relay(
        self, upstream: AsyncIterator[StreamResponse], owner: Owner, call: _Call
    ) -> AsyncGenerator[Event]:
        outcome = "ok"
        items = aiter(upstream)
        try:
            while True:
                # Idle limit between two downstream events (PROTO-005), whatever the
                # transport does with its own read timeout.
                with anyio.fail_after(self._stream_idle_timeout):
                    try:
                        item = await anext(items)
                    except StopAsyncIteration:
                        break
                event: Task | Message | TaskStatusUpdateEvent | TaskArtifactUpdateEvent
                if item.HasField("task"):
                    event = item.task
                    task_id, context_id = item.task.id, item.task.context_id
                elif item.HasField("message"):
                    event = item.message
                    task_id, context_id = item.message.task_id, item.message.context_id
                elif item.HasField("status_update"):
                    event = item.status_update
                    task_id, context_id = item.status_update.task_id, item.status_update.context_id
                elif item.HasField("artifact_update"):
                    event = item.artifact_update
                    task_id = item.artifact_update.task_id
                    context_id = item.artifact_update.context_id
                else:
                    continue
                await self._record(owner, task_id, context_id, call)
                call.event.task_id = task_id or call.event.task_id
                call.event.context_id = context_id or call.event.context_id
                await self._inspect_response(event, call)
                yield event
        except GeneratorExit:
            outcome = "client_disconnected"
            raise
        except Exception as exc:
            outcome = ""
            raise self._fail(call, exc) from None
        finally:
            if outcome:
                call.finish(self._audit, outcome)
            close = getattr(items, "aclose", None)
            if close is not None:
                with anyio.CancelScope(shield=True):
                    try:
                        await close()
                    except Exception:  # the stream is already broken; nothing to report
                        log.debug("closing the downstream stream failed", exc_info=True)

    # ---- tasks ---------------------------------------------------------------------------

    async def on_get_task(self, params: GetTaskRequest, context: ServerCallContext) -> Task | None:
        call = self._start(context, "GetTask")
        call.event.task_id = params.id
        try:
            _, owner = self._owner(context)
            if not await self._owns(params.id, owner, call):
                raise _not_found()
            task = await self._bounded(
                self._agent(context).client.get_task(
                    params, context=self._client_context(context, call, stream=False)
                )
            )
            await self._inspect_response(task, call)
        except Exception as exc:
            raise self._fail(call, exc) from None
        call.event.context_id = task.context_id or None
        call.finish(self._audit, "ok")
        return task

    async def on_cancel_task(
        self, params: CancelTaskRequest, context: ServerCallContext
    ) -> Task | None:
        call = self._start(context, "CancelTask")
        call.event.task_id = params.id
        try:
            _, owner = self._owner(context)
            if not await self._owns(params.id, owner, call):
                raise _not_found()
            task = await self._bounded(
                self._agent(context).client.cancel_task(
                    params, context=self._client_context(context, call, stream=False)
                )
            )
            await self._inspect_response(task, call)
        except Exception as exc:
            raise self._fail(call, exc) from None
        call.event.context_id = task.context_id or None
        call.finish(self._audit, "ok")
        return task

    async def on_list_tasks(
        self, params: ListTasksRequest, context: ServerCallContext
    ) -> ListTasksResponse:
        """The caller's own tasks for this alias, from the ownership store (TSK-005).

        The agent's own ListTasks is never called: it would list every caller's tasks (the
        agent sees only the gateway). Pages come from the store, each task is read from the
        agent with GetTask. Status and timestamp filters apply after the read, so a page can
        hold fewer tasks than ``pageSize``; ``nextPageToken`` is still correct.
        """
        call = self._start(context, "ListTasks")
        try:
            _, owner = self._owner(context)
            if call.held is not None:  # it would list the user's other tasks too
                raise UnsupportedOperationError(message="Not available under a task grant")
            limit = params.page_size or DEFAULT_LIST_TASKS_PAGE_SIZE
            if limit < 0:
                raise InvalidParamsError(message="pageSize must be positive")
            limit = min(limit, MAX_LIST_TASKS_PAGE_SIZE)
            offset = _decode_page_token(params.page_token)
            page = await self._ownership.list_tasks(
                owner, context_id=params.context_id, offset=offset, limit=limit
            )
            tasks = await self._fetch_tasks(
                self._agent(context),
                page.task_ids,
                params,
                self._client_context(context, call, stream=False),
            )
            shown: list[Task] = []
            for task in tasks:
                try:
                    await self._inspect_response(task, call)
                except _DlpBlocked:
                    continue  # one withheld task must not hide the others; GetTask says why
                shown.append(task)
        except Exception as exc:
            raise self._fail(call, exc) from None
        resp = ListTasksResponse(tasks=shown, page_size=limit, total_size=page.total)
        if offset + limit < page.total:
            resp.next_page_token = _encode_page_token(offset + limit)
        call.finish(self._audit, "ok")
        return resp

    async def _fetch_tasks(
        self,
        agent: ResolvedAgent,
        task_ids: list[str],
        params: ListTasksRequest,
        options: ClientCallContext,
    ) -> list[Task]:
        found: dict[str, Task] = {}
        limiter = anyio.CapacityLimiter(LIST_FANOUT)

        async def fetch(task_id: str) -> None:
            req = GetTaskRequest(id=task_id)
            if params.HasField("history_length"):
                req.history_length = params.history_length
            async with limiter:
                try:
                    found[task_id] = await self._bounded(
                        agent.client.get_task(req, context=options)
                    )
                except TaskNotFoundError:
                    pass  # the agent forgot it (its own retention); skip

        async with anyio.create_task_group() as tg:
            for task_id in task_ids:
                tg.start_soon(fetch, task_id)

        after = (
            params.status_timestamp_after.ToDatetime()
            if params.HasField("status_timestamp_after")
            else None
        )
        out: list[Task] = []
        for task_id in task_ids:  # keep the store's newest-first order
            task = found.get(task_id)
            if task is None:
                continue
            if params.status and task.status.state != params.status:
                continue
            if after is not None and (
                not task.status.HasField("timestamp") or task.status.timestamp.ToDatetime() <= after
            ):
                continue
            if not params.include_artifacts:
                del task.artifacts[:]
            out.append(task)
        return out

    # ---- not offered through the gateway in R1 (PROTO-003) --------------------------------

    def _push_unsupported(self, context: ServerCallContext, method: str) -> A2AError:
        self._start(context, method).finish(self._audit, "unsupported", "deny")
        return PushNotificationNotSupportedError()

    async def on_create_task_push_notification_config(
        self, params: TaskPushNotificationConfig, context: ServerCallContext
    ) -> TaskPushNotificationConfig:
        raise self._push_unsupported(context, "CreateTaskPushNotificationConfig")

    async def on_get_task_push_notification_config(
        self, params: GetTaskPushNotificationConfigRequest, context: ServerCallContext
    ) -> TaskPushNotificationConfig:
        raise self._push_unsupported(context, "GetTaskPushNotificationConfig")

    async def on_list_task_push_notification_configs(
        self, params: ListTaskPushNotificationConfigsRequest, context: ServerCallContext
    ) -> ListTaskPushNotificationConfigsResponse:
        raise self._push_unsupported(context, "ListTaskPushNotificationConfigs")

    async def on_delete_task_push_notification_config(
        self, params: DeleteTaskPushNotificationConfigRequest, context: ServerCallContext
    ) -> None:
        raise self._push_unsupported(context, "DeleteTaskPushNotificationConfig")

    async def on_get_extended_agent_card(
        self, params: GetExtendedAgentCardRequest, context: ServerCallContext
    ) -> AgentCard:
        self._start(context, "GetExtendedAgentCard").finish(self._audit, "unsupported", "deny")
        raise ExtendedAgentCardNotConfiguredError()
