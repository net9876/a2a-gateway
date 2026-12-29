"""The signed-in user through the gateway and the payment-hold agent (ADR 0015).

Real gateway and agent; Entra and the MCP Gateway are stand-ins that check what the real ones
check (audience, actor, signed limits). ``scripts/e2e_user_identity.py`` runs the same with the
real MCP Gateway and payment server.
"""

from __future__ import annotations

import asyncio
import base64
import json
import re
import sys
import time
import uuid
from collections.abc import AsyncIterator, Callable
from contextlib import AsyncExitStack, asynccontextmanager
from contextvars import ContextVar
from dataclasses import replace
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs

import httpx
import httpx2
import jwt
import pytest
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey
from mcp.server import MCPServer
from openai import AsyncOpenAI
from pydantic import SecretStr

from a2agw import cli
from a2agw.app import create_app as create_gateway
from a2agw.audit.events import MemorySink
from a2agw.config import Settings
from a2agw.identity.on_behalf_of import (
    HEADER,
    DelegationSigner,
    EntraOnBehalfOf,
    Exchanged,
    IdentityError,
)
from a2agw.registry.manifests import Registry, load_registry, parse_caller

from .conftest import AUDIENCE, CHAIN_KEY, GATEWAY, ISSUER, Keys, msg_v10

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "agents"))
from chat_orchestrator.dialogue import Orchestrator  # noqa: E402
from chat_orchestrator.gateway import USER_TOKEN, GatewayClient, GatewayError, user_token  # noqa: E402
from chat_orchestrator.planner import Planner  # noqa: E402
from chat_orchestrator.server import Chat  # noqa: E402
from chat_orchestrator.sessions import Sessions  # noqa: E402
from chat_orchestrator.sign_in import EntraSignIn, SignInError, User  # noqa: E402
from payment_hold.analyst import NO_RECORD, Analyst  # noqa: E402
from payment_hold.server import create_user_app  # noqa: E402
from payment_hold.user import (  # noqa: E402
    DELEGATION_HEADER,
    ExchangeFailed,
    TokenRules,
    entra_exchange,
    user_tools,
)

TENANT = "tenant-1"
ALICE, BOB = "alice-oid", "bob-oid"
CHAT_APP, GATEWAY_APP, AGENT_APP = "chat-app", "a2a-gateway-app", "payment-hold-user-app"
OTHER_CALLER = "machine-orchestrator"
ALIAS = "payment-hold-user"
AGENT_AUDIENCE = "api://a2agw-payment-hold-user"
MCP_AUDIENCE = "api://mcpgw-lab"
SEED = base64.urlsafe_b64encode(b"k" * 32).decode().rstrip("=")
SECRET_REASON = "BEN_VERIFICATION"
READER: ContextVar[str] = ContextVar("reader")  # who the stand-in MCP Gateway answers


class World:
    def __init__(self, keys: Keys) -> None:
        self.keys = keys
        self.audit = MemorySink()
        self.exchanges: list[tuple[str, str]] = []
        self.refuse_exchange = False
        self.agent_headers: list[dict[str, str]] = []
        self.mcp_calls: list[dict[str, Any]] = []
        self.model_requests: list[str] = []
        self.gw: httpx.AsyncClient = None  # type: ignore[assignment]

    # --- stand-in for Entra ---

    async def exchange(self, assertion: str, scope: str) -> Exchanged:
        """The gateway's exchange: a token made for the gateway in, one for the agent out."""
        if self.refuse_exchange:
            raise IdentityError("interaction_required")
        return Exchanged(self._obo(assertion, AUDIENCE, GATEWAY_APP, scope), time.time() + 600)

    async def agent_exchange(self, token: str) -> str:
        return self._obo(token, AGENT_AUDIENCE, AGENT_APP, f"{MCP_AUDIENCE}/Mcp.Access")

    def _obo(self, assertion: str, audience: str, actor: str, scope: str) -> str:
        key = self.keys.private.public_key()
        claims = jwt.decode(assertion, key, algorithms=["RS256"], audience=audience)
        assert "scp" in claims, "an app-only token cannot be exchanged"
        aud, _, name = scope.rpartition("/")
        self.exchanges.append((claims["oid"], scope))
        return self.user_token(claims["oid"], client=actor, aud=aud, scp=name)

    def user_token(self, user: str = ALICE, *, client: str = CHAT_APP, **claims: Any) -> str:
        return self.keys.token(
            client,
            **{
                "scp": "A2A.Access",
                "oid": user,
                "tid": TENANT,
                "roles": ["A2a.Payments"],
                **claims,
            },
        )

    # --- stand-in for the MCP Gateway ---

    def mcp_app(self) -> Any:
        server = MCPServer("gateway")
        world = self

        @server.tool(name="minibank-payments.get_payment")
        def get_payment(payment_id: str) -> dict[str, str]:  # pyright: ignore[reportUnusedFunction]
            if READER.get() != ALICE:
                raise ValueError("No such payment")
            return {"payment_id": payment_id, "status": "held", "reason": SECRET_REASON}

        @server.tool(name="minibank-policy-mcp.get_hold_policy")
        def get_hold_policy(reason_code: str) -> dict[str, str]:  # pyright: ignore[reportUnusedFunction]
            return {"policyId": "MB-BEN-001", "version": "1.0", "markdown": "1. Verify."}

        inner = server.streamable_http_app(streamable_http_path="/mcp", host="mcp.test")
        signer = DelegationSigner(SEED, key_id="a2agw-1", issuer=GATEWAY)
        raw = signer.public_key()
        trusted = Ed25519PublicKey.from_public_bytes(base64.urlsafe_b64decode(raw + "="))

        async def app(scope: Any, receive: Any, send: Any) -> None:
            if scope["type"] == "http":
                headers = {k.decode(): v.decode() for k, v in scope["headers"]}
                token = headers["authorization"].removeprefix("Bearer ")
                key = world.keys.private.public_key()
                who = jwt.decode(token, key, algorithms=["RS256"], audience=MCP_AUDIENCE)
                limits = jwt.decode(
                    headers[DELEGATION_HEADER.lower()],
                    trusted,
                    algorithms=["EdDSA"],
                    audience=MCP_AUDIENCE,
                    issuer=GATEWAY,
                )
                assert who["azp"] == limits["actor"] == AGENT_APP
                assert (who["tid"], who["oid"]) == (limits["tid"], limits["sub"])
                READER.set(who["oid"])
                world.mcp_calls.append({**limits, "oid": who["oid"], "headers": headers})
            await inner(scope, receive, send)

        return server, app

    def model(self, request: httpx2.Request) -> httpx2.Response:
        """Looks the payment up, then the policy when a reason came back, then answers."""
        body = json.loads(request.content)
        self.model_requests.append(request.content.decode())
        tools = [m for m in body["messages"] if m["role"] == "tool"]
        user = next(m["content"] for m in body["messages"] if m["role"] == "user")
        payment = re.findall(r"PAY-\d{4}", user)[0]
        calls: list[tuple[str, dict[str, str]]] = []
        if not tools:
            calls = [("get_payment", {"payment_id": payment})]
        elif len(tools) == 1 and SECRET_REASON in tools[0]["content"]:
            calls = [("get_hold_policy", {"reason_code": SECRET_REASON})]
        message: dict[str, Any] = {"role": "assistant", "content": None if calls else "Done."}
        if calls:
            name, args = calls[0]
            function = {"name": name, "arguments": json.dumps(args)}
            message["tool_calls"] = [{"id": "c1", "type": "function", "function": function}]
        choice = {"index": 0, "message": message, "finish_reason": "stop"}
        answer = {"id": "x", "object": "chat.completion", "created": 0, "model": "m"}
        return httpx2.Response(200, json={**answer, "choices": [choice]})

    # --- calls ---

    async def rpc(self, token: str, method: str, params: dict[str, Any]) -> httpx.Response:
        return await self.gw.post(
            f"/agents/{ALIAS}",
            json={"jsonrpc": "2.0", "id": uuid.uuid4().hex, "method": method, "params": params},
            headers={"Authorization": f"Bearer {token}", "A2A-Version": "1.0"},
        )

    async def ask(self, user: str = ALICE, text: str = "Why is PAY-1042 held?", **ids: str) -> Any:
        answer = await self.rpc(self.user_token(user), "SendMessage", msg_v10(text, **ids))
        assert answer.status_code == 200, answer.text
        return answer.json()["result"]["task"]


@asynccontextmanager
async def running(server: MCPServer) -> AsyncIterator[None]:
    """The server's task group in a task of its own: a fixture may end in another one."""
    ready, stop = asyncio.Event(), asyncio.Event()

    async def run() -> None:
        async with server.session_manager.run():
            ready.set()
            await stop.wait()

    task = asyncio.create_task(run())
    await ready.wait()
    yield
    stop.set()
    await task


def lab_registry() -> Registry:
    """The lab's own manifests, with the new agent approved."""
    registry = load_registry(ROOT / "deploy" / "lab" / "registry")
    agent = replace(registry.agents[ALIAS], state="approved")
    return replace(registry, agents={**registry.agents, ALIAS: agent})


@pytest.fixture
async def make(keys: Keys, monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[Callable[..., Any]]:
    monkeypatch.setenv("A2AGW_CALLER_LAB_CHAT_USER_CLIENT_ID", CHAT_APP)
    monkeypatch.setenv("A2AGW_CALLER_LAB_ORCHESTRATOR_CLIENT_ID", OTHER_CALLER)
    monkeypatch.setenv("A2AGW_PAYMENT_HOLD_USER_CLIENT_ID", AGENT_APP)
    async with AsyncExitStack() as stack:

        async def build(registry: Registry | None = None, **settings: Any) -> World:
            w = World(keys)
            server, mcp_app = w.mcp_app()
            await stack.enter_async_context(running(server))
            model_http = httpx2.AsyncClient(transport=httpx2.MockTransport(w.model))
            model = AsyncOpenAI(
                base_url="http://model.test/v1", api_key="x", http_client=model_http
            )
            tools = user_tools(
                "http://mcp.test/mcp",
                w.agent_exchange,
                transport=httpx2.ASGITransport(app=mcp_app),
            )
            manifests = registry or lab_registry()
            inner = create_user_app(
                manifests.agents[ALIAS].endpoint,
                Analyst(model, "chat", tools),
                TokenRules(ISSUER, AGENT_AUDIENCE, GATEWAY_APP),
                lambda _: keys.private.public_key(),
            )

            async def agent(scope: Any, receive: Any, send: Any) -> None:
                if scope["type"] == "http" and scope["method"] == "POST":
                    w.agent_headers.append({k.decode(): v.decode() for k, v in scope["headers"]})
                await inner(scope, receive, send)

            async def jwks() -> dict[str, Any]:
                return keys.jwks

            options: dict[str, Any] = {
                "public_url": GATEWAY,
                "issuer": ISSUER,
                "audiences": [AUDIENCE],
                "audit_chain": False,
                "chain_keys": [SecretStr(CHAIN_KEY)],
                "card_check_enabled": False,
                "delegation_key": SecretStr(SEED),
            } | settings
            app = create_gateway(
                Settings(**options),
                registry=manifests,
                http_factory=lambda _: httpx.AsyncClient(transport=httpx.ASGITransport(app=agent)),
                jwks=jwks,
                audit=w.audit,
                token_exchanger=w,
            )
            w.gw = await stack.enter_async_context(
                httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url=GATEWAY)
            )
            w.app = app  # type: ignore[attr-defined]
            return w

        yield build


@pytest.fixture
async def w(make: Callable[..., Any]) -> World:
    return await make()


# --- The positive path ----------------------------------------------------------------------


@pytest.mark.req("IDN-006", "AUZ-001")
async def test_only_the_entitled_user_gets_the_payment(w: World) -> None:
    alice = await w.ask(ALICE)
    assert alice["status"]["state"] == "TASK_STATE_COMPLETED", alice
    assert SECRET_REASON in json.dumps(alice)
    bob = await w.ask(BOB)
    assert SECRET_REASON not in json.dumps(bob)
    # Same tool, same agent; the answer does not tell a denied payment from a missing one.
    said = [bob["status"][k] for k in ("state",)] + [
        p["text"] for p in bob["status"]["message"]["parts"]
    ]
    assert said == ["TASK_STATE_FAILED", NO_RECORD.format("PAY-1042")]

    assert {c["oid"] for c in w.mcp_calls} == {ALICE, BOB}
    limits = w.mcp_calls[0]
    assert limits["origin"] == "lab-chat-user"
    assert limits["tools"] == [
        "minibank-payments.get_payment",
        "minibank-policy-mcp.get_hold_policy",
    ]
    calls = [e for e in w.audit.events if e.event == "a2a.call"]
    assert [(e.caller_kind, e.caller, e.user_id, e.tenant_id) for e in calls] == [
        ("agent_for_user", "lab-chat-user", ALICE, TENANT),
        ("agent_for_user", "lab-chat-user", BOB, TENANT),
    ]
    assert calls[0].root_id == limits["chain"]  # one ID joins the audit of both gateways


@pytest.mark.req("IDN-003", "IDN-004", "SEC-001")
async def test_each_hop_has_its_own_token_and_audit_has_none(w: World) -> None:
    token = w.user_token()
    await w.rpc(token, "SendMessage", msg_v10("PAY-1042?"))
    to_agent = w.agent_headers[0]["authorization"].removeprefix("Bearer ")
    to_mcp = w.mcp_calls[0]["headers"]["authorization"].removeprefix("Bearer ")
    assert len({token, to_agent, to_mcp}) == 3
    seen = [jwt.decode(t, options={"verify_signature": False}) for t in (to_agent, to_mcp)]
    assert [(c["aud"], c["azp"], c["oid"]) for c in seen] == [
        (AGENT_AUDIENCE, GATEWAY_APP, ALICE),
        (MCP_AUDIENCE, AGENT_APP, ALICE),
    ]
    audit = " ".join(repr(e) for e in w.audit.events)
    for secret in (token, to_agent, to_mcp, w.agent_headers[0][HEADER.lower()], SECRET_REASON):
        assert secret not in audit
    assert not any(t in m for m in w.model_requests for t in (token, to_agent, to_mcp))


@pytest.mark.req("TSK-001", "TSK-002")
async def test_task_and_context_belong_to_one_user(w: World) -> None:
    task = await w.ask(ALICE)
    ids = {"taskId": task["id"], "contextId": task["contextId"]}
    for method, params in (
        ("GetTask", {"id": task["id"]}),
        ("CancelTask", {"id": task["id"]}),
        ("SendMessage", msg_v10("PAY-1042", **ids)),
        ("SendMessage", msg_v10("PAY-1042", contextId=task["contextId"])),
    ):
        answer = await w.rpc(w.user_token(BOB), method, params)
        assert "error" in answer.json(), method
        assert SECRET_REASON not in answer.text
    listed = await w.rpc(w.user_token(BOB), "ListTasks", {})
    assert task["id"] not in listed.text
    mine = await w.rpc(w.user_token(ALICE), "GetTask", {"id": task["id"]})
    assert SECRET_REASON in mine.text


async def test_agent_itself_separates_users(w: World) -> None:
    """Behind the gateway's own check: the agent's task store is per user as well."""
    task = await w.ask(ALICE)
    owned = w.audit.events[-1].task_id
    assert task["id"] == owned
    downstream = w.agent_headers[0] | {
        "authorization": f"Bearer {w._obo(w.user_token(BOB), AUDIENCE, GATEWAY_APP, AGENT_AUDIENCE + '/Agent.Access')}"
    }
    catalog_agent = w.app.state.gateway.catalog._agents[ALIAS]  # type: ignore[attr-defined]
    answer = await catalog_agent.http.post(
        catalog_agent.manifest.endpoint,
        json={"jsonrpc": "2.0", "id": 1, "method": "GetTask", "params": {"id": owned}},
        headers={k: v for k, v in downstream.items() if k not in ("content-length", "host")},
    )
    assert "error" in answer.json()


async def test_concurrent_users_do_not_mix(w: World) -> None:
    users = [ALICE, BOB] * 8
    tasks = await asyncio.gather(*(w.ask(u) for u in users))
    assert [SECRET_REASON in json.dumps(t) for t in tasks] == [u == ALICE for u in users]


# --- Intersection and discovery ----------------------------------------------------------------


@pytest.mark.req("AUZ-001", "REG-005")
async def test_discovery_and_calls_follow_the_user(w: World) -> None:
    await w.app.state.card_checker.run_once()  # type: ignore[attr-defined]
    allowed, denied = w.user_token(ALICE), w.user_token(BOB, roles=["A2a.Something"])
    for token, status, aliases in ((allowed, 200, [ALIAS]), (denied, 404, [])):
        headers = {"Authorization": f"Bearer {token}"}
        listed = await w.gw.get("/agents", headers=headers)
        assert [a["alias"] for a in listed.json()["agents"]] == aliases
        card = await w.gw.get(f"/agents/{ALIAS}/.well-known/agent-card.json", headers=headers)
        assert card.status_code == status
        call = await w.rpc(token, "SendMessage", msg_v10("PAY-1042"))
        assert call.status_code == status
    assert {e.policy_id for e in w.audit.events if e.event == "access.denied"} == {
        "a2agw.not_allowed"
    }


@pytest.mark.parametrize(
    ("claims", "reason"),
    [
        ({"scp": None}, "user_required"),  # the acting caller without a user
        ({"client": OTHER_CALLER}, "caller_not_delegated"),  # allowed user, wrong app
        ({"client": "unknown-app"}, "unknown_client"),
        ({"scp": "Other"}, "missing_user_scope"),
        ({"oid": None}, "missing_user"),
        ({"tid": None}, "missing_tenant"),
        ({"aud": "api://elsewhere"}, "wrong_audience"),
        ({"iss": "https://evil.test"}, "wrong_issuer"),
        ({"exp": int(time.time()) - 3600}, "token_expired"),
    ],
)
async def test_invalid_identity_is_refused(w: World, claims: dict[str, Any], reason: str) -> None:
    answer = await w.rpc(w.user_token(**claims), "SendMessage", msg_v10("PAY-1042"))
    assert answer.status_code == 401
    assert w.audit.events[-1].reason == reason
    assert w.agent_headers == [] and w.exchanges == []


async def test_machine_caller_never_reaches_the_user_agent(make: Callable[..., Any]) -> None:
    registry = lab_registry()
    agent = registry.agents[ALIAS]
    both = replace(agent, allowed_callers=agent.allowed_callers | {"lab-orchestrator"})
    w = await make(replace(registry, agents={**registry.agents, ALIAS: both}))
    answer = await w.rpc(w.keys.token(OTHER_CALLER), "SendMessage", msg_v10("PAY-1042"))
    assert answer.status_code == 404
    assert w.audit.events[-1].policy_id == "a2agw.user_required"


async def test_caller_limits_narrow_the_agents(make: Callable[..., Any]) -> None:
    registry = lab_registry()
    chat = replace(
        registry.callers["lab-chat-user"],
        tools=frozenset({"minibank-policy-mcp.get_hold_policy", "other.tool"}),
    )
    w = await make(replace(registry, callers={**registry.callers, chat.name: chat}))
    await w.ask()
    assert w.mcp_calls[0]["tools"] == ["minibank-policy-mcp.get_hold_policy"]


# --- Never downgraded ------------------------------------------------------------------------------


@pytest.mark.req("IDN-006")
async def test_failed_exchange_never_calls_the_agent(w: World) -> None:
    w.refuse_exchange = True
    answer = await w.rpc(w.user_token(), "SendMessage", msg_v10("PAY-1042"))
    assert (answer.status_code, answer.json()) == (503, {"error": "user_token_unavailable"})
    event = w.audit.events[-1]
    assert (event.event, event.reason, event.user_id) == (
        "identity.unavailable",
        "interaction_required",
        ALICE,
    )
    assert w.agent_headers == []


async def test_without_a_signing_key_the_agent_is_not_called(make: Callable[..., Any]) -> None:
    w = await make(delegation_key=None)
    answer = await w.rpc(w.user_token(), "SendMessage", msg_v10("PAY-1042"))
    assert answer.status_code == 503
    assert w.agent_headers == []


async def test_limits_end_with_the_users_token(w: World) -> None:
    exp = int(time.time()) + 120
    await w.rpc(w.user_token(exp=exp), "SendMessage", msg_v10("PAY-1042"))
    assert w.mcp_calls[0]["exp"] <= exp


@pytest.mark.parametrize(
    "change",
    [
        {"authorization": None},
        {"authorization": "app-only"},
        {"authorization": "wrong-actor"},
        {"authorization": "wrong-audience"},
        {HEADER.lower(): None},
    ],
)
async def test_agent_refuses_anything_but_the_gateway_for_a_user(
    w: World, change: dict[str, str | None]
) -> None:
    await w.ask()
    tokens = {
        "app-only": w.keys.token(GATEWAY_APP, aud=AGENT_AUDIENCE, oid="x", tid=TENANT),
        "wrong-actor": w.user_token(client="evil", aud=AGENT_AUDIENCE, scp="Agent.Access"),
        "wrong-audience": w.user_token(client=GATEWAY_APP, scp="Agent.Access"),
    }
    headers = {k: v for k, v in w.agent_headers[0].items() if k not in ("content-length", "host")}
    for name, value in change.items():
        headers.pop(name)
        if value is not None:
            headers[name] = f"Bearer {tokens[value]}"
    http = w.app.state.gateway.catalog._agents[ALIAS].http  # type: ignore[attr-defined]
    body = {"jsonrpc": "2.0", "id": 1, "method": "SendMessage", "params": msg_v10("PAY-1042")}
    before = len(w.mcp_calls)
    answer = await http.post("http://a2agw-payment-hold-user/", json=body, headers=headers)
    assert answer.status_code == 401
    assert len(w.mcp_calls) == before


# --- The exchanges -----------------------------------------------------------------------------------


async def test_gateway_exchange_request_and_errors() -> None:
    forms: list[dict[str, list[str]]] = []
    answers = [
        httpx.Response(200, json={"access_token": "new", "expires_in": 60}),
        httpx.Response(400, json={"error": "invalid_grant", "error_description": "user x"}),
        httpx.Response(500, text="oops"),
    ]

    def handle(request: httpx.Request) -> httpx.Response:
        forms.append(parse_qs(request.content.decode()))
        return answers.pop(0)

    async def proof() -> str:
        return "mi-token"

    entra = EntraOnBehalfOf(
        token_url="https://login.test/token",
        client_id=GATEWAY_APP,
        client_assertion=proof,
        audiences={"api://x": "api://registered"},
        transport=httpx.MockTransport(handle),
        clock=lambda: 0.0,
    )
    assert await entra.exchange("user-token", "api://x/Y") == Exchanged("new", 60.0)
    assert (forms[0]["assertion"], forms[0]["client_assertion"]) == (["user-token"], ["mi-token"])
    assert forms[0]["scope"] == ["api://registered/Y"]
    for code in ("invalid_grant", "identity_provider_unavailable"):
        with pytest.raises(IdentityError) as exc:
            await entra.exchange("user-token", "api://x/Y")
        assert str(exc.value) == code


async def test_agent_exchange_fails_closed() -> None:
    async def proof() -> str:
        return "mi-token"

    exchange = entra_exchange(
        token_url="https://login.test/token",
        client_id=AGENT_APP,
        scope="api://mcp/Mcp.Access",
        client_assertion=proof,
        transport=httpx2.MockTransport(lambda _: httpx2.Response(400, json={"error": "x"})),
    )
    with pytest.raises(ExchangeFailed):
        await exchange("user-token")


# --- Two users in the same chat orchestrator --------------------------------------------------------------


class SyntheticSignIn:
    """Signs in the next user of the list, with a token for the gateway as Entra would."""

    def __init__(self, w: World, *users: tuple[str, list[str]]) -> None:
        self._w, self._users = w, list(users)

    async def begin(self, redirect_uri: str) -> tuple[str, str, dict[str, Any]]:
        state = uuid.uuid4().hex
        return f"{redirect_uri}?state={state}", state, {}

    async def finish(self, flow: dict[str, Any], query: dict[str, str]) -> User:
        user, roles = self._users.pop(0)
        return User(user, user, token=self._w.user_token(user, roles=roles), token_seconds=600)


def plan(request: httpx2.Request) -> httpx2.Response:
    """The chat's model: asks the one agent offered, or says there is none."""
    body = json.loads(request.content)
    listed = next(m["content"] for m in body["messages"] if "Available agents" in m["content"])
    name, args = "no_agent", {"message": "No agent."}
    if ALIAS in listed:
        name, args = "delegate", {"alias": ALIAS, "task": "Why is PAY-1042 held?"}
    call = {"name": name, "arguments": json.dumps(args)}
    message = {
        "role": "assistant",
        "content": None,
        "tool_calls": [{"id": "c", "type": "function", "function": call}],
    }
    choice = {"index": 0, "message": message, "finish_reason": "tool_calls"}
    head = {"id": "x", "object": "chat.completion", "created": 0, "model": "m"}
    return httpx2.Response(200, json={**head, "choices": [choice]})


@pytest.mark.req("IDN-006")
async def test_two_users_of_one_chat_get_only_their_own(w: World) -> None:
    await w.app.state.card_checker.run_once()  # type: ignore[attr-defined]
    model_http = httpx2.AsyncClient(transport=httpx2.MockTransport(plan))
    model = AsyncOpenAI(base_url="http://model.test/v1", api_key="x", http_client=model_http)
    orchestrator = Orchestrator(GatewayClient(GATEWAY, user_token, w.gw), Planner(model, "chat"))
    pays = ["A2a.Payments"]
    chat = Chat(
        orchestrator,
        SyntheticSignIn(w, (ALICE, pays), (BOB, pays), ("carol", [])),
        "http://chat.test",
    )

    async def session() -> httpx.AsyncClient:
        http = httpx.AsyncClient(
            transport=httpx.ASGITransport(app=chat.app()),
            base_url="http://chat.test",
            headers={"Origin": "http://chat.test"},
        )
        there = await http.get("/login")
        back = await http.get(there.headers["location"])
        assert back.headers["location"] == "/"
        assert not any("eyJ" in v for v in http.cookies.values())  # the token stays in the server
        return http

    async def ask(http: httpx.AsyncClient) -> tuple[str, str]:
        chat_id = (await http.post("/api/chats", json={})).json()["id"]
        body = {"id": uuid.uuid4().hex, "text": "Why is PAY-1042 held?"}
        sent = await http.post(f"/api/chats/{chat_id}/messages", json=body)
        assert sent.status_code == 202, sent.text
        async with asyncio.timeout(20):
            while True:
                view = await http.get(f"/api/chats/{chat_id}")
                if view.json()["stage"] is None:
                    return chat_id, view.text
                await asyncio.sleep(0.01)

    alice, bob, carol = [await session() for _ in range(3)]
    (alice_chat, for_alice), (_, for_bob), (_, for_carol) = await asyncio.gather(
        ask(alice), ask(bob), ask(carol)
    )
    assert SECRET_REASON in for_alice
    assert SECRET_REASON not in for_bob and "No record could be read" in for_bob
    assert SECRET_REASON not in for_carol and ALIAS not in for_carol
    assert {c["oid"] for c in w.mcp_calls} == {ALICE, BOB}
    assert (await bob.get(f"/api/chats/{alice_chat}")).status_code == 404
    await chat.stop()
    for http in (alice, bob, carol, model_http):
        await http.aclose()


# --- The chat ------------------------------------------------------------------------------------------


async def test_chat_calls_as_the_user_of_the_running_turn_only() -> None:
    seen: list[str] = []

    async def handle(request: httpx.Request) -> httpx.Response:
        await asyncio.sleep(0)
        seen.append(request.headers["authorization"])
        return httpx.Response(200, json={"agents": []})

    async with httpx.AsyncClient(transport=httpx.MockTransport(handle)) as http:
        client = GatewayClient("http://gw.test", user_token, http, list_attempts=1)

        async def turn(token: str) -> None:
            USER_TOKEN.set(token)
            await client.list_agents()

        await asyncio.gather(*(asyncio.create_task(turn(t)) for t in ("a", "b", "c")))
        assert sorted(seen) == ["Bearer a", "Bearer b", "Bearer c"]
        with pytest.raises(GatewayError, match="gateway_sign_in"):
            await client.list_agents()
        assert len(seen) == 3


async def test_sign_in_keeps_the_gateway_token_on_the_server_until_it_expires(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    result: dict[str, Any] = {
        "id_token_claims": {"oid": ALICE, "tid": TENANT, "name": "Alice"},
        "access_token": "gateway-token",
        "expires_in": 600,
    }
    asked: list[list[str]] = []

    class App:
        def initiate_auth_code_flow(self, scopes: list[str], **_: Any) -> dict[str, str]:
            asked.append(scopes)
            return {"auth_uri": "https://login.test", "state": "s"}

        def acquire_token_by_auth_code_flow(self, *_: Any) -> dict[str, Any]:
            return result

    sign_in = EntraSignIn(TENANT, CHAT_APP, lambda: "mi", "api://gw/A2A.Access")
    monkeypatch.setattr(sign_in, "_app", App)
    await sign_in.begin("https://chat.test/auth/callback")
    assert asked == [["api://gw/A2A.Access"]]
    user = await sign_in.finish({}, {})
    assert user.token == "gateway-token" and "gateway-token" not in repr(user)

    now = 0.0
    sessions = Sessions(clock=lambda: now)
    cookie = sessions.create(user)
    assert sessions.get(cookie) is not None
    now = 601.0
    assert sessions.get(cookie) is None  # sign in again; no other identity takes over
    del result["access_token"]
    with pytest.raises(SignInError):
        await sign_in.finish({}, {})


def test_sessions_of_plain_sign_in_last_as_before() -> None:
    now = 0.0
    sessions = Sessions(clock=lambda: now)
    cookie = sessions.create(User("u", "U"))
    now = 7 * 3600.0
    assert sessions.get(cookie) is not None


def test_a_caller_that_runs_an_agent_for_users_is_marked_as_delegated() -> None:
    """It may exist since ADR 0016, but only continues tasks: tests/test_task_grants.py."""
    doc = {"name": "agent-caller", "client_id_env": "X", "agent": "echo", "on_behalf_of": True}
    assert parse_caller("x", doc).delegated_agent
    assert not parse_caller("x", {**doc, "on_behalf_of": False}).delegated_agent


def test_cli_prints_the_public_key_only(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setenv("A2AGW_DELEGATION_KEY", SEED)
    assert cli.main(["delegation-key", "public"]) == 0
    out = capsys.readouterr().out
    public = DelegationSigner(SEED, key_id="x", issuer="x").public_key()
    assert json.loads(out) == {"a2agw-1": public} and SEED not in out
