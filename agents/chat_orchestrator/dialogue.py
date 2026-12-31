"""The dialogue: one conversation, one turn at a time.

A turn is: list the agents, let the model choose, send one A2A message, wait for the task. The
agent's text is shown as it came, with its evidence next to it; no second model call rewrites it,
so nothing can be added to it here.
"""

from __future__ import annotations

import asyncio
import json
import logging
import time
import uuid
from collections.abc import Mapping
from dataclasses import dataclass, field
from typing import Any, Literal, cast

from agent_context import ContextPolicy, load_policy
from opentelemetry.trace import Span

from chat_orchestrator import tracing
from chat_orchestrator.catalog import AgentOption
from chat_orchestrator.gateway import GatewayClient, GatewayError, Reply
from chat_orchestrator.planner import (
    Ask,
    Continue,
    Delegate,
    Memo,
    NoAgent,
    OpenQuestion,
    Planner,
    PlannerError,
    Role,
    Said,
    Start,
)

log = logging.getLogger("chat_orchestrator")

Stage = Literal["finding", "choosing", "sending", "waiting"]
Retry = Literal["again", "check", "may_repeat"]
"""What the retry button does. ``again``: no agent ran, start over. ``check``: the task is known,
read it again and send nothing. ``may_repeat``: the agent may have run already; starting over could
run it twice, so the user decides."""

NO_AGENTS = "No agent is available to this chat right now."
FAILURES = {
    "gateway_sign_in": "The chat could not sign in to the A2A Gateway.",
    "not_available": "The chosen agent is no longer available to this chat.",
    "rate_limited": "Too many calls right now. Wait a minute and try again.",
    "refused": "The gateway refused this message. Remove any secrets or card numbers and rephrase it.",
    "agent_unavailable": "The agent is not available at the moment.",
    "agent_unreachable": "The agent did not answer the gateway.",
    "unreachable": "The A2A Gateway did not answer.",
    "invalid_answer": "The answer could not be read.",
    "answer_withheld": "The agent answered, but the gateway withheld the answer.",
    "task_not_found": "The agent no longer has this task. It probably restarted.",
    "still_running": "The agent is still working on this.",
    "auth_required": "The agent needs a sign-in that this chat does not support.",
    "model_unavailable": "The model that chooses an agent did not answer.",
    "no_valid_choice": "The model did not make a valid choice. Try to rephrase the request.",
    "context_overflow": "This request is too long for the chat. Shorten it or start a new chat.",
    "budget_exceeded": "The budget for this work is used up or cannot be checked.",
    "chat_changed": "This chat was continued somewhere else. You now see the latest state. "
    "Check it before you send your message again.",
    "interrupted": "The chat restarted before the answer was saved. The agent may have run.",
    "approval_required": "This action needs an approval that this chat cannot give.",
    "task_not_allowed": "You may not start this task here.",
    "task_ended": "The authorization of this task has ended. Ask again to start a new one.",
    "grants_unavailable": "The A2A Gateway cannot authorize tasks right now.",
    "internal": "Something went wrong in the chat.",
}


# The gateway found that the user's words do not name one task on one resource (ADR 0016).
CLARIFY = {
    "resource_missing": "Which {resource} do you mean? Please write its ID.",
    "resource_ambiguous": "One {resource} at a time, please. Which one should I start with?",
    "resource_mismatch": "Which {resource} do you mean? Please write its ID.",
    "intent_unclear": "I can only do this: {task} It changes nothing. Should I do that? "
    "Then please write it again with the ID and without the other request.",
}


@dataclass(frozen=True, slots=True)
class Timing:
    """The turn runs in the background, so only single requests face the 240 s ingress limit."""

    wait_seconds: float = 210.0
    """For the task after it was sent. Above the payment-hold agent's 150 s (ADR 0007)."""
    task_wait_seconds: float = 560.0
    """For an authorized task, which passes several agents; below the life of its grant."""
    poll_first: float = 1.0
    poll_max: float = 5.0
    agent_retry_pause: float = 31.0
    """Before the one repeat when the gateway could not read the agent's card. The gateway
    remembers that failure for 30 s."""


@dataclass(slots=True)
class Message:
    role: Role
    text: str
    id: str = field(default_factory=lambda: uuid.uuid4().hex)
    kind: Literal["request", "answer", "question", "no_agent", "failed"] = "request"
    agent: dict[str, str] | None = None
    evidence: tuple[dict[str, Any], ...] = ()
    task_id: str | None = None
    trace_id: str | None = None
    authorized: str | None = None
    """Set when the text comes from a task under a grant: which task on which resource. The user
    sees the text; the model only gets this line (CTX-004)."""

    def view(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "role": self.role,
            "kind": self.kind,
            "text": self.text,
            "agent": self.agent,
            "evidence": list(self.evidence),
            "task_id": self.task_id,
            "trace_id": self.trace_id,
        }


@dataclass(frozen=True, slots=True)
class OpenTask:
    alias: str
    name: str
    task_id: str
    context_id: str | None
    question: str = ""
    grant: str | None = field(default=None, repr=False)
    """The root grant of an authorized task. Stays on the server, with this conversation."""
    subject: str | None = None
    """With a grant: the task type and the resource, as the gateway authorized them."""


@dataclass(slots=True)
class Failure:
    code: str
    retry: Retry
    trace_id: str

    def view(self) -> dict[str, str]:
        return {
            "code": self.code,
            "message": FAILURES[self.code],
            "retry": self.retry,
            "trace_id": self.trace_id,
        }


@dataclass(slots=True)
class Conversation:
    id: str = field(default_factory=lambda: uuid.uuid4().hex)
    messages: list[Message] = field(default_factory=list[Message])
    waiting_for_user: OpenTask | None = None
    """An agent's task in ``input-required``."""
    unfinished: OpenTask | None = None
    """A sent task whose result has not been read yet (``check``)."""
    contexts: dict[str, str] = field(default_factory=dict[str, str])
    """A2A context per agent, so its tasks in this conversation belong together."""
    asked_about: list[str] = field(default_factory=list[str])
    """The user's earlier messages that belong to the request a question was asked about."""
    memo: Memo = field(default_factory=Memo)
    notes: tuple[str, ...] = field(default=(), repr=False)
    """Long-term notes of the user for the running turn. Not part of the saved chat."""
    version: int = 0
    """Of the saved state; 0 is not saved."""
    unsure: str = ""
    """A write whose result is not known."""
    unsaved: bool = False
    """The turn has its result, but the database does not yet. It counts as running until then:
    another window would otherwise read the older state."""
    stage: Stage | None = None
    """Set while a turn runs."""
    agent: dict[str, str] | None = None
    failure: Failure | None = None

    @property
    def busy(self) -> bool:
        return self.stage is not None or self.unsaved

    @property
    def title(self) -> str:
        return self.messages[0].text[:60] if self.messages else "New chat"

    def view(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "title": self.title,
            "messages": [m.view() for m in self.messages],
            "stage": self.stage or ("saving" if self.unsaved else None),
            "agent": self.agent,
            "failure": self.failure.view() if self.failure else None,
        }


class _Turn:
    """What a failure needs to know."""

    def __init__(self, trace_id: str) -> None:
        self.trace_id = trace_id
        self.sent = False
        self.alias = "none"
        self.outcome = "internal"
        self.authorized: str | None = None


class Orchestrator:
    def __init__(
        self, gateway: GatewayClient, planner: Planner, timing: Timing | None = None
    ) -> None:
        self._gateway = gateway
        self._planner = planner
        self._timing = timing or Timing()
        self._policy = load_policy("chat")

    async def run(self, chat: Conversation) -> None:
        """Answer the last user message, or finish reading an unfinished task. Never raises,
        except when cancelled. The caller has set ``chat.stage``."""
        started = time.monotonic()
        with tracing.turn() as (span, trace_id):
            turn = _Turn(trace_id)
            chat.failure = None
            try:
                if chat.unfinished is not None:
                    turn.sent, turn.alias = True, chat.unfinished.alias
                    chat.stage = "waiting"
                    turn.authorized = chat.unfinished.subject
                    await self._finish(chat, chat.unfinished, None, turn)
                else:
                    await self._answer(chat, turn)
            except GatewayError as exc:
                self._failed(chat, turn, exc.code, exc.sent != "no")
            except PlannerError as exc:
                self._failed(chat, turn, exc.code, False)
            except Exception as exc:
                # Type only: an exception's text can quote content (IDN-004).
                log.error("turn failed: %s", type(exc).__name__)
                self._failed(chat, turn, "internal", turn.sent)
            finally:
                chat.stage = None
                self._report(chat, turn, span, time.monotonic() - started)

    def _failed(self, chat: Conversation, turn: _Turn, code: str, may_have_run: bool) -> None:
        retry: Retry = (
            "check" if chat.unfinished is not None else "may_repeat" if may_have_run else "again"
        )
        chat.failure = Failure(code if code in FAILURES else "internal", retry, turn.trace_id)
        turn.outcome = chat.failure.code

    @staticmethod
    def _report(chat: Conversation, turn: _Turn, span: Span, seconds: float) -> None:
        span.set_attributes({"chat.alias": turn.alias, "chat.outcome": turn.outcome})
        log.info(
            json.dumps(
                {
                    "event": "chat.turn",
                    "conversation": chat.id,
                    "trace_id": turn.trace_id,
                    "alias": turn.alias,
                    "outcome": turn.outcome,
                    "duration_ms": round(seconds * 1000),
                }
            )
        )

    async def _answer(self, chat: Conversation, turn: _Turn) -> None:
        chat.stage, chat.agent = "finding", None
        with tracing.step("discover"):
            self._planner.wake()
            agents = await self._gateway.list_agents()
        if chat.waiting_for_user and chat.waiting_for_user.alias not in agents:
            chat.waiting_for_user = None  # the agent was blocked or removed meanwhile
        if not agents:
            self._say(chat, turn, "no_agent", NO_AGENTS)
            return
        try:
            await self._route(chat, agents, turn)
        except GatewayError as exc:
            if exc.code != "task_not_found" or chat.waiting_for_user is None:
                raise
            # The agent lost its question (it restarted) and did nothing with the answer:
            # choose again, with the whole conversation, as a new task.
            chat.waiting_for_user = None
            await self._route(chat, agents, turn)

    async def _route(
        self, chat: Conversation, agents: Mapping[str, AgentOption], turn: _Turn
    ) -> None:
        chat.stage, chat.agent = "choosing", None
        waiting = chat.waiting_for_user
        question = None
        if waiting:
            text = AUTHORIZED_QUESTION if waiting.grant else waiting.question
            question = OpenQuestion(waiting.alias, text)
        with tracing.step("choose"):
            decision = await self._planner.decide(
                _history(chat, self._policy),
                agents,
                question,
                memo=chat.memo,
                task=chat.id,
                notes=chat.notes,
            )
        match decision:
            case Ask(question=text):
                chat.asked_about.append(chat.messages[-1].text)
                self._say(chat, turn, "question", text)
            case Start():
                await self._start(chat, agents[decision.alias], decision, turn)
            case NoAgent(message=text):
                chat.asked_about.clear()
                self._say(chat, turn, "no_agent", text)
            case Continue():
                assert waiting is not None
                await self._delegate(
                    chat, agents[waiting.alias], chat.messages[-1].text, waiting, turn
                )
            case Delegate(alias=alias, task=task):
                await self._delegate(chat, agents[alias], task, None, turn)

    async def _start(
        self, chat: Conversation, agent: AgentOption, choice: Start, turn: _Turn
    ) -> None:
        """The model proposed a task; the gateway decides, on what the user wrote."""
        said = "\n".join([*chat.asked_about, chat.messages[-1].text])
        try:
            with tracing.step("authorize", alias=agent.alias):
                grant = await self._gateway.start_task(
                    choice.task_type, choice.resource_type, choice.resource_id, said
                )
        except GatewayError as exc:
            chat.asked_about.clear()
            if exc.code != "needs_clarification" or exc.reason not in CLARIFY:
                raise
            if exc.reason == "resource_missing":  # the ID alone is the rest of this request
                chat.asked_about.append(said)
            kind = next(t for t in agent.tasks if t.task == choice.task_type)
            question = CLARIFY[exc.reason].format(
                resource=choice.resource_type, task=kind.description
            )
            self._say(chat, turn, "question", question)
            return
        subject = f"{choice.task_type} for {choice.resource_type} {choice.resource_id}"
        await self._delegate(chat, agent, choice.task, None, turn, grant, subject)

    async def _delegate(
        self,
        chat: Conversation,
        agent: AgentOption,
        text: str,
        waiting: OpenTask | None,
        turn: _Turn,
        grant: str | None = None,
        subject: str | None = None,
    ) -> None:
        chat.asked_about.clear()
        if waiting:
            grant, subject = waiting.grant, waiting.subject
        chat.stage, chat.agent = "sending", {"alias": agent.alias, "name": agent.name}
        turn.alias = agent.alias
        with tracing.step("send", alias=agent.alias):
            # Every authorized task stands alone: no context of an earlier one goes with it.
            context_id = None if grant else chat.contexts.get(agent.alias)
            reply = await self._send(agent.alias, text, waiting, context_id, grant)
        turn.sent = True
        chat.waiting_for_user = None
        if reply.context_id and not grant:
            chat.contexts[agent.alias] = reply.context_id
        task = None
        if reply.task_id:
            task = OpenTask(
                agent.alias,
                agent.name,
                reply.task_id,
                reply.context_id,
                grant=grant,
                subject=subject,
            )
            chat.unfinished = task
        chat.stage = "waiting"
        turn.authorized = subject
        await self._finish(chat, task, reply, turn)

    async def _send(
        self,
        alias: str,
        text: str,
        waiting: OpenTask | None,
        context_id: str | None,
        grant: str | None,
    ) -> Reply:
        """Sends once. The only repeat is after the gateway said it did not pass it on."""
        task_id = waiting.task_id if waiting else None
        if waiting:
            context_id = waiting.context_id
        ids = {"task_id": task_id, "context_id": context_id, "grant": grant}
        try:
            return await self._gateway.send(alias, text, **ids)
        except GatewayError as exc:
            if exc.sent != "no" or exc.code not in ("agent_unavailable", "rate_limited"):
                raise
            await asyncio.sleep(exc.retry_after or self._timing.agent_retry_pause)
        return await self._gateway.send(alias, text, **ids)

    async def _finish(
        self, chat: Conversation, task: OpenTask | None, reply: Reply | None, turn: _Turn
    ) -> None:
        if task is not None and (reply is None or reply.running):
            with tracing.step("wait", alias=task.alias):
                reply = await self._wait(chat, task)
        if reply is None or reply.running:  # a running answer without a task ID
            raise GatewayError("invalid_answer", "yes")
        chat.unfinished = None
        task_id = task.task_id if task else None
        if reply.state == "INPUT_REQUIRED" and task is not None:
            question = reply.text or "The agent needs more information."
            chat.waiting_for_user = OpenTask(
                task.alias,
                task.name,
                task.task_id,
                task.context_id,
                question,
                task.grant,
                task.subject,
            )
            self._say(chat, turn, "question", question, reply, task_id)
        elif reply.state == "COMPLETED":
            text = reply.text or (
                "The agent returned the data below."
                if reply.evidence
                else "The agent finished without an answer."
            )
            self._say(chat, turn, "answer", text, reply, task_id)
        elif reply.state == "AUTH_REQUIRED":
            raise GatewayError("auth_required", "yes")
        else:  # FAILED, REJECTED, CANCELED: the agent's own final word, not an outage
            text = reply.text or "The agent could not complete the request."
            self._say(chat, turn, "failed", text, reply, task_id)

    async def _wait(self, chat: Conversation, task: OpenTask) -> Reply:
        """Read the task until it stops. A failed read is tried again until the deadline: reading
        never makes the agent work twice."""
        seconds = self._timing.task_wait_seconds if task.grant else self._timing.wait_seconds
        deadline = time.monotonic() + seconds
        pause = self._timing.poll_first
        while time.monotonic() + pause < deadline:
            await asyncio.sleep(pause)
            pause = min(self._timing.poll_max, pause * 1.5)
            try:
                async with asyncio.timeout(max(0.0, deadline - time.monotonic())):
                    reply = await self._gateway.get_task(task.alias, task.task_id, task.grant)
            except TimeoutError:
                break
            except GatewayError as exc:
                if exc.code in ("task_not_found", "answer_withheld", "not_available", "task_ended"):
                    chat.unfinished = None  # reading it again cannot help
                    raise GatewayError(exc.code, "yes") from None
                pause = max(pause, exc.retry_after or 0.0)
                continue
            if not reply.running:
                return reply
        raise GatewayError("still_running", "yes")

    @staticmethod
    def _say(
        chat: Conversation,
        turn: _Turn,
        kind: Literal["answer", "question", "no_agent", "failed"],
        text: str,
        reply: Reply | None = None,
        task_id: str | None = None,
    ) -> None:
        chat.messages.append(
            Message(
                role="assistant",
                text=text,
                kind=kind,
                agent=chat.agent if reply else None,
                evidence=reply.evidence if reply else (),
                task_id=task_id,
                trace_id=turn.trace_id,
                authorized=turn.authorized if reply else None,
            )
        )
        turn.outcome = kind


AUTHORIZED_QUESTION = "The agent of the authorized task asked the user something."


def _history(chat: Conversation, policy: ContextPolicy) -> list[Said]:
    """The conversation for the model (CTX-002, CTX-004). Evidence is part of what was said: a
    follow-up may refer to it. Of an authorized task only the fact that it ran is told: its
    result was for the user, at that moment."""
    out: list[Said] = []
    for m in chat.messages:
        if m.authorized is not None:
            result = {"answer": "completed", "question": "asked the user something"}
            text = f"[The authorized task {m.authorized}: {result.get(m.kind, 'not completed')}. "
            out.append(Said(m.role, text + "Its content is not available here.]", facts=False))
            continue
        shown: list[dict[str, Any]] = []
        for e in m.evidence:
            data = e.get("data")
            if isinstance(data, dict):
                kept, _ = policy.select("evidence", cast(dict[str, Any], data))
                if kept:
                    shown.append(kept)
        facts = json.dumps(shown, ensure_ascii=False) if shown else ""
        short = None
        if m.kind in ("answer", "failed"):
            short = f"[An earlier answer, left out because of its size.] {facts}".strip()
        text = f"{m.text}\n{facts}" if facts else m.text
        out.append(Said(m.role, text, facts=m.kind in ("request", "answer"), short=short))
    return out
