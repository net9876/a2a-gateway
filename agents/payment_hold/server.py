"""A2A server of the payment-hold analyst.

Environment:
  PAYMENT_HOLD_TOKEN   bearer the A2A Gateway presents (required: the agent spends money)
  MCP_GATEWAY_URL      https://<mcp gateway>/mcp
  MCP_GATEWAY_SCOPE    api://<mcp gateway app>/.default
  MODEL_ENDPOINT       https://<account>.openai.azure.com/openai/v1/
  MODEL_DEPLOYMENT     chat model deployment name
  AZURE_CLIENT_ID      the agent's managed identity (unset: developer sign-in)
"""

from __future__ import annotations

import argparse
import asyncio
import hmac
import logging
import os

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
from openai import AsyncOpenAI
from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import JSONResponse
from starlette.types import ASGIApp, Receive, Scope, Send

from payment_hold.analyst import Analyst, AnalystError, payment_ids
from payment_hold.tools import mcp_gateway_tools, token_provider

log = logging.getLogger("payment_hold")

CARD_PATH = "/.well-known/agent-card.json"
MODEL_SCOPE = "https://cognitiveservices.azure.com/.default"
# Covers MCP Gateway and its tool servers starting from zero (ADR 0007). Below the lab
# gateway's downstream deadline, so the caller gets this agent's answer.
DEADLINE_SECONDS = 150.0


def make_card(url: str) -> AgentCard:
    return AgentCard(
        name="Payment-hold analyst",
        description=(
            "Explains why a MiniBank payment is on hold and what the current policy requires. "
            "Read-only; synthetic data."
        ),
        version="1.0.0",
        supported_interfaces=[
            AgentInterface(url=url, protocol_binding="JSONRPC", protocol_version=v)
            for v in ("1.0", "0.3")
        ],
        capabilities=AgentCapabilities(streaming=True),
        default_input_modes=["text/plain"],
        default_output_modes=["text/plain", "application/json"],
        skills=[
            AgentSkill(
                id="explain-payment-hold",
                name="Explain a payment hold",
                description="Give a payment ID; get its status, the hold reason and next steps.",
                tags=["payments", "policy"],
                examples=["Why is PAY-1042 on hold?"],
            )
        ],
    )


def _text(message: Message) -> str:
    return "\n".join(p.text for p in message.parts if p.text)


class PaymentHoldExecutor(AgentExecutor):
    def __init__(self, analyst: Analyst, deadline: float = DEADLINE_SECONDS) -> None:
        self._analyst = analyst
        self._deadline = deadline

    async def execute(self, context: RequestContext, event_queue: EventQueue) -> None:
        task_id, context_id = context.task_id or "", context.context_id or ""
        updater = TaskUpdater(event_queue, task_id, context_id)

        def say(text: str) -> Message:
            return new_text_message(
                text, context_id=context_id, task_id=task_id, role=Role.ROLE_AGENT
            )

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

        latest = context.get_user_input().strip()
        ids = payment_ids(latest)
        if len(ids) != 1:
            await updater.requires_input(
                say(
                    "Which payment? Send one payment ID, for example PAY-1042."
                    if not ids
                    else "One payment per task, please. Which one should I explain?"
                )
            )
            return

        headers = context.call_context.state.get("headers", {})
        trace = {k: headers[k] for k in ("traceparent", "tracestate") if k in headers}
        try:
            async with asyncio.timeout(self._deadline):
                analysis = await self._analyst.analyse(ids[0], self._question(context), trace)
        except AnalystError as exc:
            await updater.failed(say(str(exc)))
            return
        except Exception as exc:
            # Type only: messages of SDK errors can quote the request (IDN-004).
            log.error("analysis failed: %s", _cause(exc))
            await updater.failed(say("The analysis could not be completed. Try again later."))
            return
        await updater.add_artifact([new_text_part(analysis.text)], name="explanation")
        await updater.add_artifact([new_data_part(analysis.evidence.as_dict())], name="evidence")
        await updater.complete()

    @staticmethod
    def _question(context: RequestContext) -> str:
        """The user's messages in this task: the question may precede the payment ID."""
        seen: dict[str, str] = {}
        history = list(context.current_task.history) if context.current_task else []
        for m in [*history, *([context.message] if context.message else [])]:
            if m.role == Role.ROLE_USER:
                seen[m.message_id] = _text(m)
        return "\n".join(t for t in seen.values() if t)

    async def cancel(self, context: RequestContext, event_queue: EventQueue) -> None:
        await TaskUpdater(event_queue, context.task_id or "", context.context_id or "").cancel()


def _cause(exc: BaseException) -> str:
    while isinstance(exc, BaseExceptionGroup) and exc.exceptions:
        exc = exc.exceptions[0]
    cause = exc.__cause__
    return type(exc).__name__ + (f" from {type(cause).__name__}" if cause else "")


class RequireBearer:
    """Only the gateway may call the agent. The card stays readable (no secrets in it)."""

    def __init__(self, app: ASGIApp, token: str) -> None:
        if not token:
            raise ValueError("PAYMENT_HOLD_TOKEN must be set")
        self._app = app
        self._expected = f"Bearer {token}".encode()

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] == "http" and scope["path"] != CARD_PATH:
            got = Request(scope).headers.get("authorization", "").encode()
            if not hmac.compare_digest(got, self._expected):
                await JSONResponse({"error": "unauthorized"}, status_code=401)(scope, receive, send)
                return
        await self._app(scope, receive, send)


def create_app(url: str, analyst: Analyst, token: str) -> RequireBearer:
    card = make_card(url)
    handler = DefaultRequestHandler(
        agent_executor=PaymentHoldExecutor(analyst),
        task_store=InMemoryTaskStore(),
        agent_card=card,
    )
    routes = [
        *create_agent_card_routes(card),
        *create_jsonrpc_routes(handler, rpc_url="/", enable_v0_3_compat=True),
    ]
    return RequireBearer(Starlette(routes=routes), token)


def analyst_from_env() -> Analyst:
    env = os.environ
    client_id = env.get("AZURE_CLIENT_ID")
    model = AsyncOpenAI(
        base_url=env["MODEL_ENDPOINT"],
        api_key=token_provider(MODEL_SCOPE, client_id),
        timeout=30.0,
        max_retries=1,
    )
    tools = mcp_gateway_tools(
        env["MCP_GATEWAY_URL"], token_provider(env["MCP_GATEWAY_SCOPE"], client_id)
    )
    return Analyst(model, env["MODEL_DEPLOYMENT"], tools)


def main() -> None:
    import uvicorn

    parser = argparse.ArgumentParser()
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=9103)
    parser.add_argument("--url", default=None, help="URL the card advertises")
    args = parser.parse_args()
    logging.basicConfig(level=logging.INFO)
    for noisy in ("httpx", "httpx2", "openai", "mcp", "azure"):
        logging.getLogger(noisy).setLevel(logging.WARNING)
    url = args.url or f"http://127.0.0.1:{args.port}/"
    app = create_app(url, analyst_from_env(), os.environ.get("PAYMENT_HOLD_TOKEN", ""))
    uvicorn.run(app, host=args.host, port=args.port)


if __name__ == "__main__":
    main()
