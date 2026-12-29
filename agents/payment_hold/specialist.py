"""Three specialists of one task: payment-lead, fraud-check, compliance-check (ADR 0016).

    chat -> payment-lead -> fraud-check -> compliance-check

Each reads one record through the MCP Gateway with its own tool, then passes the task on
through the A2A Gateway. There is no model here: what is read and who is asked is fixed, and
both gateways check it again. A specialist works only for a signed-in user and only under a
task grant: it exchanges the user's token once per audience, returns the chain and the grant it
was given with its own calls, and never works as itself.

    python -m payment_hold.specialist --role payment-lead

Environment: as user mode of ``payment_hold.server``, without the model, plus (not for
compliance-check, which asks nobody)
  A2A_GATEWAY_URL      https://<a2a gateway>
  A2A_GATEWAY_SCOPE    api://<a2a gateway app>/A2A.Access (delegated)
"""

from __future__ import annotations

import argparse
import asyncio
import hashlib
import logging
import os
import re
import time
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass
from typing import Any, cast

import httpx2
import jwt
from a2a.helpers.proto_helpers import new_data_part, new_task, new_text_message, new_text_part
from a2a.server.agent_execution import AgentExecutor, RequestContext
from a2a.server.events.event_queue import EventQueue
from a2a.server.request_handlers import DefaultRequestHandler
from a2a.server.routes.agent_card_routes import create_agent_card_routes
from a2a.server.routes.jsonrpc_routes import create_jsonrpc_routes
from a2a.server.tasks import InMemoryTaskStore, TaskUpdater
from a2a.types import (
    AgentCapabilities,
    AgentCard,
    AgentInterface,
    AgentSkill,
    Message,
    Role,
    TaskState,
)
from google.protobuf.json_format import MessageToDict
from starlette.applications import Starlette

from payment_hold.analyst import ConnectTools, payment_ids
from payment_hold.tools import token_provider
from payment_hold.user import (
    ACTING_FOR,
    CHAIN_HEADER,
    EXCHANGE_SCOPE,
    GRANT_HEADER,
    STATE_CALLER,
    Caller,
    Exchange,
    KeyFor,
    RequireUser,
    TokenRules,
    UserContextBuilder,
    entra_exchange,
    user_tools,
)

log = logging.getLogger("payment_hold.specialist")

Record = dict[str, Any]
_CODE = re.compile(r"^[A-Z][A-Z_]{1,39}$")


@dataclass(frozen=True, slots=True)
class Kind:
    alias: str
    name: str
    description: str
    skill: str
    example: str
    tool: str
    section: str
    """Name of this specialist's part of the evidence."""
    next: str | None
    seconds: float
    """Deadline. Longer than the next specialist's, shorter than the task's grant; it covers
    agents, both gateways and tool servers that start from zero."""


KINDS = {
    k.alias: k
    for k in (
        Kind(
            "payment-lead",
            "Payment review lead",
            "Reviews a held MiniBank payment together with the fraud and compliance agents: "
            "status, risk signals and the policy that applies. Read-only; synthetic data.",
            "Review a payment hold",
            "Review the hold on PAY-1042 with fraud and compliance.",
            "minibank-payments.get_payment",
            "payment",
            "fraud-check",
            510.0,
        ),
        Kind(
            "fraud-check",
            "Fraud check",
            "Reads the risk signals of a held payment and asks compliance for the policy.",
            "Check risk signals",
            "Check the risk signals of PAY-1042.",
            "minibank-payments.get_risk_signals",
            "risk",
            "compliance-check",
            330.0,
        ),
        Kind(
            "compliance-check",
            "Compliance check",
            "Reads the hold policy that applies to a hold reason.",
            "Find the hold policy",
            "Which policy applies to BEN_VERIFICATION?",
            "minibank-policy-mcp.get_hold_policy",
            "policy",
            None,
            150.0,
        ),
    )
}


class Stop(Exception):
    """The task ends here; the message is safe to show to the caller."""


@dataclass(frozen=True, slots=True)
class Answer:
    text: str
    evidence: Record


AskNext = Callable[[str, Caller, str, Record, str, dict[str, str], float], Awaitable[Answer]]
"""``(alias, caller, text, data, message_id, trace headers, deadline)``"""


# --- The next hop, through the A2A Gateway --------------------------------------------------------


class NextAgent:
    """One message, then reading its task. The same message ID for every try: the gateway
    counts it once and gives the same grant again."""

    def __init__(
        self,
        base_url: str,
        exchange: Exchange,
        *,
        transport: httpx2.AsyncBaseTransport | None = None,
        pause: float = 2.0,
        tries: int = 3,
    ) -> None:
        self._base = base_url.rstrip("/")
        self._exchange = exchange
        self._transport = transport
        self._pause = pause
        self._tries = tries

    async def ask(
        self,
        alias: str,
        caller: Caller,
        text: str,
        data: Record,
        message_id: str,
        trace: dict[str, str],
        deadline: float,
    ) -> Answer:
        failed = Stop(f"The {alias} agent could not complete its part.")
        if not caller.chain or not caller.grant:
            raise failed
        headers = {
            **trace,
            "Authorization": f"Bearer {await self._exchange(caller.token)}",
            "A2A-Version": "1.0",
            CHAIN_HEADER: caller.chain,
            GRANT_HEADER: caller.grant,
        }
        message = {
            "messageId": message_id,
            "role": "ROLE_USER",
            "parts": [{"text": text}, {"data": data}],
        }
        params = {"message": message, "configuration": {"returnImmediately": True}}
        async with httpx2.AsyncClient(
            headers=headers, timeout=200.0, transport=self._transport
        ) as http:
            url = f"{self._base}/agents/{alias}"
            result = await self._rpc(http, url, "SendMessage", params, self._tries)
            task = _dict(result.get("task"))
            task_id = task.get("id")
            if not isinstance(task_id, str):
                raise failed
            pause = self._pause / 2
            while (state := _state(task)) in ("SUBMITTED", "WORKING", "UNSPECIFIED"):
                if time.monotonic() > deadline:
                    raise failed
                await asyncio.sleep(pause)
                pause = min(5.0, pause * 1.5)
                task = await self._rpc(http, url, "GetTask", {"id": task_id}, self._tries)
        if state != "COMPLETED":
            raise failed
        texts: list[str] = []
        evidence: Record = {}
        for artifact in _dicts(task.get("artifacts")):
            for part in _dicts(artifact.get("parts")):
                if isinstance(part.get("text"), str):
                    texts.append(part["text"])
                evidence |= _dict(part.get("data"))
        return Answer("\n\n".join(texts), evidence)

    async def _rpc(
        self, http: httpx2.AsyncClient, url: str, method: str, params: Record, tries: int
    ) -> Record:
        body = {"jsonrpc": "2.0", "id": 1, "method": method, "params": params}
        for left in reversed(range(tries)):
            code = "unreachable"
            try:
                response = await http.post(url, json=body)
                doc = _dict(response.json()) if response.status_code == 200 else {}
                if isinstance(doc.get("result"), dict):
                    return doc["result"]
                error = _dict(doc.get("error")).get("code")
                code = f"{response.status_code}/{error}" if error else str(response.status_code)
                # A refusal is final; an agent or gateway that is still starting is not.
                again = response.status_code in (429, 502, 503, 504) or error == -32603
            except (httpx2.HTTPError, ValueError):
                again = True
            if not again or not left:
                log.warning("%s refused or failed: %s", method, code)
                break
            await asyncio.sleep(self._pause * (tries - left) * 4)
        raise Stop("The next agent could not be reached or refused the call.")


def _dict(value: object) -> Record:
    return cast(Record, value) if isinstance(value, dict) else {}


def _dicts(value: object) -> list[Record]:
    return [_dict(v) for v in cast(list[object], value)] if isinstance(value, list) else []


def _state(task: Mapping[str, Any]) -> str:
    raw = _dict(task.get("status")).get("state")
    return str(raw or "").removeprefix("TASK_STATE_") or "UNSPECIFIED"


# --- The work -------------------------------------------------------------------------------------


class Specialist:
    def __init__(self, kind: Kind, tools: ConnectTools, ask: AskNext | None) -> None:
        self.kind = kind
        self._tools = tools
        self._ask = ask

    async def work(
        self, text: str, data: Record, caller: Caller, task_id: str, trace: dict[str, str]
    ) -> Answer:
        kind, deadline = self.kind, time.monotonic() + self.kind.seconds - 10
        if kind.section == "policy":
            key, value = "reason_code", str(data.get("reason_code", ""))
            if not _CODE.match(value):
                raise Stop("A hold reason code is needed.")
        else:
            named = payment_ids(str(data["payment_id"]) if "payment_id" in data else text)
            if len(named) != 1:
                raise Stop("Name one payment, for example PAY-1042.")
            key, value = "payment_id", named[0]
        ACTING_FOR.set(caller)
        async with self._tools(trace) as call:
            result = await call(kind.tool, {key: value})
        if result.data is None:  # not shared with this user, or it does not exist: same answer
            raise Stop(f"No record could be read for {value}.")
        own, line, onward = self._read(value, result.data, data)
        if kind.next is None or onward is None:
            return Answer(line, {kind.section: own})
        assert self._ask is not None
        message_id = hashlib.sha256(f"{task_id}/{kind.next}".encode()).hexdigest()[:32]
        ask_text = f"Continue the review of {value}."
        rest = await self._ask(kind.next, caller, ask_text, onward, message_id, trace, deadline)
        return Answer(f"{line}\n\n{rest.text}", {kind.section: own, **rest.evidence})

    def _read(self, value: str, found: Record, given: Record) -> tuple[Record, str, Record | None]:
        """Evidence, one line of text, and what the next specialist is told. Only fields that
        are known by name go on."""
        if self.kind.section == "payment":
            status, reason = str(found.get("status")), str(found.get("reason"))
            own = {"payment_id": value, "status": status, "reason": reason}
            if status != "held":
                return own, f"{value} is {status}, not held.", None
            return own, f"{value} is held: {reason}.", {"payment_id": value, "reason_code": reason}
        if self.kind.section == "risk":
            level = str(found.get("risk_level"))
            signals = [str(s) for s in found.get("signals") or []]
            line = f"Fraud check: {level} risk ({', '.join(signals) or 'no signals'})."
            own = {"payment_id": value, "risk_level": level, "signals": signals}
            return own, line, {"reason_code": str(given.get("reason_code", ""))}
        own = {"policy_id": found.get("policyId"), "policy_version": found.get("version")}
        line = f"Compliance: policy {own['policy_id']} version {own['policy_version']} applies."
        steps = str(found.get("markdown", "")).strip()[:3000]
        return own, f"{line}\n\n{steps}" if steps else line, None


class SpecialistExecutor(AgentExecutor):
    def __init__(self, specialist: Specialist) -> None:
        self._specialist = specialist

    async def execute(self, context: RequestContext, event_queue: EventQueue) -> None:
        task_id, context_id = context.task_id or "", context.context_id or ""
        updater = TaskUpdater(event_queue, task_id, context_id)

        def say(text: str) -> Message:
            return new_text_message(
                text, context_id=context_id, task_id=task_id, role=Role.ROLE_AGENT
            )

        if context.current_task is None:
            history = [context.message] if context.message else None
            await event_queue.enqueue_event(
                new_task(task_id, context_id, TaskState.TASK_STATE_SUBMITTED, history=history)
            )
        await updater.start_work()
        headers = context.call_context.state.get("headers", {})
        trace = {k: headers[k] for k in ("traceparent", "tracestate") if k in headers}
        caller = context.call_context.state.get(STATE_CALLER)
        data: Record = {}
        for part in context.message.parts if context.message else []:
            if part.HasField("data"):
                data |= _dict(MessageToDict(part.data))
        try:
            if not isinstance(caller, Caller) or not caller.delegation:
                raise Stop("This agent works only on an authorized task.")
            async with asyncio.timeout(self._specialist.kind.seconds):
                answer = await self._specialist.work(
                    context.get_user_input(), data, caller, task_id, trace
                )
        except Stop as exc:
            await updater.failed(say(str(exc)))
            return
        except Exception as exc:
            # Type only: messages of SDK errors can quote the request (IDN-004).
            log.error("%s failed: %s", self._specialist.kind.alias, type(exc).__name__)
            await updater.failed(say("This part of the review could not be completed."))
            return
        await updater.add_artifact([new_text_part(answer.text)], name="review")
        await updater.add_artifact([new_data_part(answer.evidence)], name="evidence")
        await updater.complete()

    async def cancel(self, context: RequestContext, event_queue: EventQueue) -> None:
        await TaskUpdater(event_queue, context.task_id or "", context.context_id or "").cancel()


# --- The server -----------------------------------------------------------------------------------


def make_card(kind: Kind, url: str) -> AgentCard:
    return AgentCard(
        name=kind.name,
        description=kind.description,
        version="1.0.0",
        supported_interfaces=[
            AgentInterface(url=url, protocol_binding="JSONRPC", protocol_version="1.0")
        ],
        capabilities=AgentCapabilities(streaming=False),
        default_input_modes=["text/plain", "application/json"],
        default_output_modes=["text/plain", "application/json"],
        skills=[
            AgentSkill(
                id=kind.alias,
                name=kind.skill,
                description=kind.description,
                tags=["payments", kind.section],
                examples=[kind.example],
            )
        ],
    )


def create_app(url: str, specialist: Specialist, rules: TokenRules, key_for: KeyFor) -> RequireUser:
    card = make_card(specialist.kind, url)
    handler = DefaultRequestHandler(
        agent_executor=SpecialistExecutor(specialist),
        task_store=InMemoryTaskStore(),
        agent_card=card,
    )
    routes = [
        *create_agent_card_routes(card),
        *create_jsonrpc_routes(handler, rpc_url="/", context_builder=UserContextBuilder()),
    ]
    return RequireUser(Starlette(routes=routes), rules, key_for, grants=True)


def app_from_env(kind: Kind, url: str) -> RequireUser:
    env = os.environ
    authority = f"https://login.microsoftonline.com/{env['TENANT_ID']}"
    keys = jwt.PyJWKClient(f"{authority}/discovery/v2.0/keys", timeout=10)

    def exchange(scope: str) -> Exchange:
        return entra_exchange(
            token_url=f"{authority}/oauth2/v2.0/token",
            client_id=env["AGENT_CLIENT_ID"],
            scope=scope,
            client_assertion=token_provider(EXCHANGE_SCOPE, env["AZURE_CLIENT_ID"]),
        )

    tools = user_tools(
        env["MCP_GATEWAY_URL"], exchange(env["MCP_GATEWAY_SCOPE"]), names={kind.tool: kind.tool}
    )
    ask = (
        NextAgent(env["A2A_GATEWAY_URL"], exchange(env["A2A_GATEWAY_SCOPE"])).ask
        if kind.next
        else None
    )
    return create_app(
        url,
        Specialist(kind, tools, ask),
        TokenRules(f"{authority}/v2.0", env["AGENT_AUDIENCE"], env["A2A_GATEWAY_CLIENT_ID"]),
        lambda token: keys.get_signing_key_from_jwt(token).key,
    )


def main() -> None:
    import uvicorn

    parser = argparse.ArgumentParser()
    parser.add_argument("--role", required=True, choices=sorted(KINDS))
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=9104)
    parser.add_argument("--url", default=None, help="URL the card advertises")
    args = parser.parse_args()
    logging.basicConfig(level=logging.INFO)
    for noisy in ("httpx", "httpx2", "mcp", "azure"):
        logging.getLogger(noisy).setLevel(logging.WARNING)
    url = args.url or f"http://127.0.0.1:{args.port}/"
    uvicorn.run(app_from_env(KINDS[args.role], url), host=args.host, port=args.port)


if __name__ == "__main__":
    main()
