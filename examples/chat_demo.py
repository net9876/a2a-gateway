"""The agent chat on this computer, in one process: chat -> gateway -> agents -> tools.

    uv run python examples/chat_demo.py        # then open http://localhost:9200

The chat, the gateway and the payment-hold agent are the real ones. Not real: the sign-in (none),
the tokens (a key made at start), the MiniBank tools (two fixed answers) and, by default, the
model: a word counter stands in for it, so nothing leaves the computer and nothing costs money.
With MODEL_ENDPOINT and MODEL_DEPLOYMENT set, both models are that deployment (``az login`` first;
this uses paid tokens).

``--slow SECONDS`` makes the payment lookup slow, to see progress and "check for the result".
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import re
import sys
import time
import uuid
from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any

os.environ.setdefault("OTEL_INSTRUMENTATION_A2A_SDK_ENABLED", "false")
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "agents"))

import httpx
import httpx2
import jwt
import uvicorn
from a2a.server.request_handlers.response_helpers import agent_card_to_dict
from chat_orchestrator import tracing
from chat_orchestrator.dialogue import Orchestrator
from chat_orchestrator.gateway import GatewayClient
from chat_orchestrator.planner import Planner
from chat_orchestrator.server import MODEL_SCOPE, Chat
from chat_orchestrator.sign_in import LocalSignIn
from cryptography.hazmat.primitives.asymmetric import rsa
from echo_agent import create_agent_app
from echo_agent import make_card as echo_card
from jwt.algorithms import RSAAlgorithm
from openai import AsyncOpenAI
from payment_hold import server as payment_hold
from payment_hold.analyst import Analyst, CallTool, ToolResult
from payment_hold.tools import token_provider

from a2agw.app import create_app
from a2agw.config import Settings
from a2agw.registry.cards import card_pin
from a2agw.registry.manifests import AgentManifest, CallerManifest, Credential, Registry

ISSUER, AUDIENCE, CLIENT = "https://demo.invalid/v2.0", "api://demo", "demo-chat"
HOLD_URL, ECHO_URL = "http://payment-hold.demo/", "http://echo.demo/"

PAYMENTS = {
    "PAY-1042": {"payment_id": "PAY-1042", "status": "held", "reason": "BEN_VERIFICATION"},
    "PAY-1030": {"payment_id": "PAY-1030", "status": "released", "reason": "NONE"},
}
POLICY = {"policyId": "MB-BEN-001", "version": "1.0", "markdown": "1. Verify the beneficiary."}


def tools(slow: float) -> Callable[..., Any]:
    async def call(name: str, arguments: dict[str, str]) -> ToolResult:
        if name == "get_payment":
            await asyncio.sleep(slow)
            return ToolResult(PAYMENTS.get(arguments["payment_id"]))
        return ToolResult(POLICY)

    @asynccontextmanager
    async def connect(_: dict[str, str]) -> AsyncIterator[CallTool]:
        yield call

    return connect


def _words(text: str) -> set[str]:
    return set(re.findall(r"[a-z]{4,}", text.lower()))


def stand_in(request: httpx2.Request) -> httpx2.Response:
    """Instead of a model: counts common words. Only for this demo."""
    body = json.loads(request.content)
    offered = {t["function"]["name"] for t in body["tools"]}
    messages: list[dict[str, Any]] = body["messages"]
    user = [m["content"] for m in messages if m["role"] == "user"][-1]
    text: str | None = None
    call: tuple[str, dict[str, str]] | None = None
    if "get_payment" in offered:  # the payment-hold agent
        results = [json.loads(m["content"]) for m in messages if m["role"] == "tool"]
        if not results:
            call = "get_payment", {"payment_id": user.split()[1]}
        elif results[-1].get("status") == "held":
            call = "get_hold_policy", {"reason_code": results[-1]["reason"]}
        elif "policyId" in results[-1]:
            text = (
                f"{results[0]['payment_id']} is held: the beneficiary is not verified "
                "(BEN_VERIFICATION). Policy MB-BEN-001 v1.0 requires verifying the beneficiary."
            )
        else:
            text = f"{results[0]['payment_id']} is not on hold."
    elif "continue_task" in offered:
        call = "continue_task", {}
    else:
        listed = next(m["content"] for m in messages if "Available agents" in m["content"])
        agents: list[dict[str, Any]] = json.loads(listed.split("\n", 1)[1])
        scores = {a["alias"]: len(_words(user) & _words(json.dumps(a))) for a in agents}
        best = max(scores, key=lambda alias: scores[alias])
        if scores[best]:
            call = "delegate", {"alias": best, "task": user}
        else:
            names = ", ".join(a["name"] for a in agents)
            call = "no_agent", {"message": f"No agent here can do that. Available: {names}."}
    message: dict[str, Any] = {"role": "assistant", "content": text}
    if call:
        function = {"name": call[0], "arguments": json.dumps(call[1])}
        message["tool_calls"] = [{"id": uuid.uuid4().hex, "type": "function", "function": function}]
    choice = {"index": 0, "message": message, "finish_reason": "stop"}
    head = {"id": "demo", "object": "chat.completion", "created": 0, "model": "stand-in"}
    return httpx2.Response(200, json={**head, "choices": [choice]})


def model_client() -> tuple[AsyncOpenAI, str]:
    endpoint = os.environ.get("MODEL_ENDPOINT")
    if endpoint:
        client = AsyncOpenAI(base_url=endpoint, api_key=token_provider(MODEL_SCOPE, None))
        return client, os.environ["MODEL_DEPLOYMENT"]
    http = httpx2.AsyncClient(transport=httpx2.MockTransport(stand_in))
    return AsyncOpenAI(base_url="http://stand-in.invalid/v1", api_key="x", http_client=http), "demo"


def build(port: int, slow: float) -> Any:
    model, deployment = model_client()
    agent_token = uuid.uuid4().hex
    os.environ.update(DEMO_AGENT_TOKEN=agent_token, DEMO_CHAT_CLIENT_ID=CLIENT)
    apps: dict[str, Any] = {
        "payment-hold": payment_hold.create_app(
            HOLD_URL, Analyst(model, deployment, tools(slow)), agent_token
        ),
        "echo": create_agent_app(ECHO_URL),
    }
    cards = {"payment-hold": payment_hold.make_card(HOLD_URL), "echo": echo_card(ECHO_URL)}
    urls = {"payment-hold": HOLD_URL, "echo": ECHO_URL}
    registry = Registry(
        agents={
            alias: AgentManifest(
                alias=alias,
                name=card.name,
                owner="demo",
                state="approved",
                endpoint=urls[alias],
                card_url=urls[alias] + ".well-known/agent-card.json",
                card_sha256=card_pin(agent_card_to_dict(card)),
                allowed_callers=frozenset({"demo-chat"}),
                allowed_roles=frozenset(),
                credential=Credential("bearer_env", "DEMO_AGENT_TOKEN"),
            )
            for alias, card in cards.items()
        },
        callers={"demo-chat": CallerManifest("demo-chat", "DEMO_CHAT_CLIENT_ID")},
    )
    private = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    jwk = {**json.loads(RSAAlgorithm.to_jwk(private.public_key())), "kid": "demo", "use": "sig"}

    async def jwks() -> dict[str, Any]:
        return {"keys": [jwk]}

    async def token() -> str:
        now = int(time.time())
        claims = {"iss": ISSUER, "aud": AUDIENCE, "azp": CLIENT, "iat": now, "exp": now + 600}
        return jwt.encode(claims, private, algorithm="RS256", headers={"kid": "demo"})

    gateway = create_app(
        Settings(public_url="http://gateway.demo", issuer=ISSUER, audiences=[AUDIENCE]),
        registry=registry,
        http_factory=lambda m: httpx.AsyncClient(transport=httpx.ASGITransport(app=apps[m.alias])),
        jwks=jwks,
    )
    client = GatewayClient(
        "http://gateway.demo",
        token,
        httpx.AsyncClient(transport=httpx.ASGITransport(app=gateway)),
        trace_headers=tracing.headers,
    )
    orchestrator = Orchestrator(client, Planner(model, deployment))
    return Chat(orchestrator, LocalSignIn(), f"http://localhost:{port}").app()


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--port", type=int, default=9200)
    parser.add_argument("--slow", type=float, default=0.0)
    args = parser.parse_args()
    print(f"open http://localhost:{args.port}")
    uvicorn.run(build(args.port, args.slow), host="127.0.0.1", port=args.port, access_log=False)


if __name__ == "__main__":
    main()
