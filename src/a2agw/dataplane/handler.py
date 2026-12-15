"""Routing request handler: the gateway's implementation of the a2a-sdk ``RequestHandler``.

The SDK dispatcher has already parsed the request (1.0 or 0.3) into 1.0 types and will
serialize the answer back into the caller's version (ADR 0001). This handler enforces task
and context ownership (TSK-002/003), calls the downstream agent with the gateway's own client
(IDN-003), records ownership of what comes back (TSK-001) and writes one audit event per call
(AUD-001).
"""

from __future__ import annotations

import logging
import time
from collections.abc import AsyncGenerator, AsyncIterator
from dataclasses import dataclass

from a2a.client.errors import A2AClientError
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
    TaskNotFoundError,
    TaskPushNotificationConfig,
    UnsupportedOperationError,
)
from a2a.utils.constants import PROTOCOL_VERSION_0_3, VERSION_HEADER
from a2a.utils.errors import A2AError

from a2agw.audit.events import AuditEvent, AuditSink
from a2agw.dataplane.downstream import ResolvedAgent
from a2agw.identity.principal import Principal
from a2agw.tasks.ownership import Owner, OwnershipStore, may_use_context, owns_task

log = logging.getLogger(__name__)

STATE_PRINCIPAL = "a2agw.principal"
STATE_AGENT = "a2agw.agent"
STATE_REQUEST_ID = "a2agw.request_id"


@dataclass(slots=True)
class _Call:
    """Per-call audit bookkeeping."""

    event: AuditEvent
    started: float

    def finish(self, sink: AuditSink, outcome: str, decision: str = "allow") -> None:
        self.event.outcome = outcome
        self.event.decision = decision  # type: ignore[assignment]
        self.event.duration_ms = round((time.perf_counter() - self.started) * 1000, 2)
        sink(self.event)


def _not_found() -> TaskNotFoundError:
    return TaskNotFoundError(message="Task not found")


def _invalid_response() -> InvalidAgentResponseError:
    return InvalidAgentResponseError(message="The agent returned an invalid response")


def _downstream_failure() -> InternalError:
    return InternalError(message="The agent could not be reached")


class RoutingRequestHandler(RequestHandler):
    def __init__(self, *, ownership: OwnershipStore, audit: AuditSink) -> None:
        self._ownership = ownership
        self._audit = audit

    # ---- helpers -------------------------------------------------------------------------

    @staticmethod
    def _agent(context: ServerCallContext) -> ResolvedAgent:
        agent = context.state.get(STATE_AGENT)
        if not isinstance(agent, ResolvedAgent):  # the route guarantees it; fail closed
            raise InternalError(message="No agent resolved for this call")
        return agent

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
            alias=agent.manifest.alias if isinstance(agent, ResolvedAgent) else None,
            inbound_version=str(inbound) if inbound else PROTOCOL_VERSION_0_3,
            outbound_version=agent.outbound_version if isinstance(agent, ResolvedAgent) else None,
        ).with_principal(principal if isinstance(principal, Principal) else None)
        return _Call(event=event, started=time.perf_counter())

    async def _record(self, owner: Owner, task_id: str, context_id: str) -> None:
        if task_id and not await self._ownership.claim_task(task_id, owner):
            # The agent returned a task ID that belongs to another caller. Never show it.
            log.error("agent %s returned a task owned by another caller", owner.alias)
            raise _invalid_response()
        if context_id and not await self._ownership.claim_context(context_id, owner):
            log.error("agent %s returned a context owned by another caller", owner.alias)
            raise _invalid_response()

    async def _check_message(self, params: SendMessageRequest, owner: Owner, call: _Call) -> None:
        msg = params.message
        call.event.task_id = msg.task_id or None
        call.event.context_id = msg.context_id or None
        if msg.task_id and not await owns_task(self._ownership, msg.task_id, owner):
            raise _not_found()
        if msg.context_id and not await may_use_context(self._ownership, msg.context_id, owner):
            raise _not_found()

    def _fail(self, call: _Call, exc: BaseException) -> A2AError:
        """Finish the audit event and map the exception for the caller (PROTO-004)."""
        if isinstance(exc, TaskNotFoundError):
            call.finish(self._audit, "task_not_found", "deny")
            return exc
        if isinstance(exc, A2AClientError) or not isinstance(exc, A2AError):
            if not isinstance(exc, A2AClientError):
                log.exception("downstream call failed")
            call.finish(self._audit, "downstream_unavailable", "error")
            return _downstream_failure()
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
            result: Task | Message | None = None
            async for event in self._agent(context).client.send_message(params):
                if event.HasField("task"):
                    result = event.task
                    await self._record(owner, result.id, result.context_id)
                elif event.HasField("message"):
                    result = event.message
                    await self._record(owner, result.task_id, result.context_id)
                break
            if result is None:
                raise _invalid_response()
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
        except Exception as exc:
            raise self._fail(call, exc) from None
        async for event in self._relay(
            self._agent(context).stream_client.send_message(params), owner, call
        ):
            yield event

    async def on_subscribe_to_task(
        self, params: SubscribeToTaskRequest, context: ServerCallContext
    ) -> AsyncGenerator[Event]:
        call = self._start(context, "SubscribeToTask")
        call.event.task_id = params.id
        try:
            _, owner = self._owner(context)
            if not await owns_task(self._ownership, params.id, owner):
                raise _not_found()
        except Exception as exc:
            raise self._fail(call, exc) from None
        async for event in self._relay(
            self._agent(context).stream_client.subscribe(params), owner, call
        ):
            yield event

    async def _relay(
        self, upstream: AsyncIterator[StreamResponse], owner: Owner, call: _Call
    ) -> AsyncGenerator[Event]:
        outcome = "ok"
        try:
            async for item in upstream:
                event: Event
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
                await self._record(owner, task_id, context_id)
                call.event.task_id = task_id or call.event.task_id
                call.event.context_id = context_id or call.event.context_id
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

    # ---- tasks ---------------------------------------------------------------------------

    async def on_get_task(self, params: GetTaskRequest, context: ServerCallContext) -> Task | None:
        call = self._start(context, "GetTask")
        call.event.task_id = params.id
        try:
            _, owner = self._owner(context)
            if not await owns_task(self._ownership, params.id, owner):
                raise _not_found()
            task = await self._agent(context).client.get_task(params)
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
            if not await owns_task(self._ownership, params.id, owner):
                raise _not_found()
            task = await self._agent(context).client.cancel_task(params)
        except Exception as exc:
            raise self._fail(call, exc) from None
        call.event.context_id = task.context_id or None
        call.finish(self._audit, "ok")
        return task

    async def on_list_tasks(
        self, params: ListTasksRequest, context: ServerCallContext
    ) -> ListTasksResponse:
        # Needs the persistent ownership store to filter by caller (TSK-005, M2).
        call = self._start(context, "ListTasks")
        call.finish(self._audit, "unsupported", "deny")
        raise UnsupportedOperationError(message="ListTasks is not available through the gateway")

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
