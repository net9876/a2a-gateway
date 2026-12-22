"""Fixture agent for tests and the local demo. Not a product agent.

Behaviour, by the first word of the user's text:

* ``hold ...``  → the task waits for input (non-terminal; can be cancelled or continued)
* anything else → one artifact echoing the text, then completed

``--legacy`` advertises only an A2A 0.3 JSON-RPC interface, to exercise the gateway's
1.0 → 0.3 path. ``--http-json`` serves only the HTTP+JSON binding of A2A 1.0. The agent records the ``Authorization`` header it receives so tests can check
the gateway never forwards the caller's token (IDN-003).
"""

from __future__ import annotations

import argparse

from a2a.helpers.proto_helpers import new_task, new_text_message, new_text_part
from a2a.server.agent_execution import AgentExecutor, RequestContext
from a2a.server.events.event_queue import EventQueue
from a2a.server.request_handlers import DefaultRequestHandler
from a2a.server.routes.agent_card_routes import create_agent_card_routes
from a2a.server.routes.jsonrpc_routes import create_jsonrpc_routes
from a2a.server.routes.rest_routes import create_rest_routes
from a2a.server.tasks import InMemoryTaskStore, TaskUpdater
from a2a.types import AgentCapabilities, AgentCard, AgentInterface, AgentSkill, Role, TaskState
from starlette.applications import Starlette
from starlette.requests import Request
from starlette.types import ASGIApp, Receive, Scope, Send


class EchoExecutor(AgentExecutor):
    async def execute(self, context: RequestContext, event_queue: EventQueue) -> None:
        task_id = context.task_id or ""
        context_id = context.context_id or ""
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
        text = context.get_user_input().strip()
        if text.lower().startswith("hold"):
            await updater.requires_input(
                new_text_message(
                    "Waiting for more input.",
                    context_id=context_id,
                    task_id=task_id,
                    role=Role.ROLE_AGENT,
                )
            )
            return
        await updater.add_artifact([new_text_part(f"echo: {text}")], name="echo")
        await updater.complete()

    async def cancel(self, context: RequestContext, event_queue: EventQueue) -> None:
        updater = TaskUpdater(event_queue, context.task_id or "", context.context_id or "")
        await updater.cancel()


def make_card(url: str, *, legacy: bool = False, http_json: bool = False) -> AgentCard:
    versions = ["0.3"] if legacy else ["1.0"] if http_json else ["1.0", "0.3"]
    binding = "HTTP+JSON" if http_json else "JSONRPC"
    return AgentCard(
        name="Echo agent" + (" (0.3)" if legacy else " (HTTP+JSON)" if http_json else ""),
        description="Echoes text. Test fixture for the A2A Gateway.",
        version="1.0.0",
        supported_interfaces=[
            AgentInterface(url=url, protocol_binding=binding, protocol_version=v) for v in versions
        ],
        capabilities=AgentCapabilities(streaming=True),
        default_input_modes=["text/plain"],
        default_output_modes=["text/plain"],
        skills=[
            AgentSkill(id="echo", name="Echo", description="Echo the text back", tags=["test"])
        ],
    )


class HeaderRecorder:
    """ASGI middleware that keeps the headers the agent received (tests: SEC-001..003)."""

    def __init__(self, app: ASGIApp) -> None:
        self.app = app
        self.authorization: list[str | None] = []
        self.requests: list[dict[str, str]] = []
        """Headers of every request, lower-case names; ``host`` says where it was sent."""

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] == "http":
            headers = Request(scope).headers
            self.authorization.append(headers.get("authorization"))
            self.requests.append({k.lower(): v for k, v in headers.items()})
        await self.app(scope, receive, send)


def create_agent_app(url: str, *, legacy: bool = False, http_json: bool = False) -> HeaderRecorder:
    card = make_card(url, legacy=legacy, http_json=http_json)
    handler = DefaultRequestHandler(
        agent_executor=EchoExecutor(), task_store=InMemoryTaskStore(), agent_card=card
    )
    calls = (
        create_rest_routes(handler)
        if http_json
        else create_jsonrpc_routes(handler, rpc_url="/", enable_v0_3_compat=True)
    )
    return HeaderRecorder(Starlette(routes=[*create_agent_card_routes(card), *calls]))


def main() -> None:
    import uvicorn

    parser = argparse.ArgumentParser()
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=9101)
    only = parser.add_mutually_exclusive_group()
    only.add_argument("--legacy", action="store_true", help="advertise only A2A 0.3")
    only.add_argument("--http-json", action="store_true", help="serve only HTTP+JSON (1.0)")
    parser.add_argument(
        "--url", default=None, help="URL the card advertises (default http://127.0.0.1:<port>/)"
    )
    args = parser.parse_args()
    url = args.url or f"http://127.0.0.1:{args.port}/"
    app = create_agent_app(url, legacy=args.legacy, http_json=args.http_json)
    uvicorn.run(app, host=args.host, port=args.port)


if __name__ == "__main__":
    main()
