"""One task across several agents: chat -> payment-lead -> fraud-check -> compliance-check
(ADR 0016). The real gateway, its database and the three real specialists; Entra and the MCP
Gateway are stand-ins that check what the real ones check. ``scripts/e2e_multi_hop.py`` runs the
same with the real MCP Gateway and payment server.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import os
import sys
import time
import uuid
from collections.abc import AsyncIterator, Callable
from contextlib import AsyncExitStack
from dataclasses import replace
from pathlib import Path
from typing import Any

import httpx
import httpx2
import jwt
import pytest
import yaml
from mcp.server import MCPServer
from mcp.server.mcpserver import Context
from pydantic import SecretStr
from sqlalchemy.ext.asyncio import AsyncEngine

from a2agw import cli
from a2agw.app import create_app as create_gateway
from a2agw.audit.events import MemorySink
from a2agw.config import Settings
from a2agw.identity.on_behalf_of import DelegationSigner, Exchanged
from a2agw.identity.principal import Principal
from a2agw.registry.manifests import (
    ManifestError,
    Registry,
    Suspensions,
    build_registry,
    load_registry,
    read_documents,
)
from a2agw.store import models as m
from a2agw.store import registry as store
from a2agw.store.db import downgrade, sessionmaker, transaction, upgrade
from a2agw.taskgrants.service import (
    GRANT_JWT_TYPE,
    HEADER,
    PERMISSIONS_HEADER,
    GrantError,
    TaskGrants,
)

from .conftest import AUDIENCE, CHAIN_KEY, GATEWAY, ISSUER, Keys, msg_v10
from .test_user_identity import (
    ALICE,
    BOB,
    CHAT_APP,
    GATEWAY_APP,
    MCP_AUDIENCE,
    SECRET_REASON,
    SEED,
    TENANT,
    running,
)

ROOT = Path(__file__).resolve().parents[1]
LAB = ROOT / "deploy" / "lab" / "registry"
sys.path.insert(0, str(ROOT / "agents"))
from chat_orchestrator.dialogue import Conversation, Message, Orchestrator  # noqa: E402
from chat_orchestrator.gateway import GatewayClient  # noqa: E402
from chat_orchestrator.planner import Start  # noqa: E402
from payment_hold.specialist import KINDS, NextAgent, Specialist, create_app  # noqa: E402
from payment_hold.user import (  # noqa: E402
    CHAIN_HEADER,
    DELEGATION_HEADER,
    TokenRules,
    user_tools,
)

pytestmark = pytest.mark.req("AUZ-004", "AUZ-005", "AUZ-006", "DLG-003")

LEAD, FRAUD, COMPLIANCE = "payment-lead", "fraud-check", "compliance-check"
AGENTS = (LEAD, FRAUD, COMPLIANCE)
MCP_APP, MACHINE = "mcp-gateway-app", "machine-orchestrator"
TASK = "explain-payment-hold"
QUESTION = "Why is PAY-1042 on hold?"
APPS = {a: f"{a}-app" for a in AGENTS}


def audience(alias: str) -> str:
    return f"api://a2agw-{alias}"


class World:
    def __init__(self, keys: Keys) -> None:
        self.keys = keys
        self.audit = MemorySink()
        self.received: dict[str, list[dict[str, str]]] = {a: [] for a in AGENTS}
        """Headers of every message each agent got: what a compromised agent would hold."""
        self.tool_calls: list[dict[str, Any]] = []
        self.break_replies = 0
        self.gw: httpx.AsyncClient = None  # type: ignore[assignment]
        self.app: Any = None

    @property
    def grants(self) -> TaskGrants:
        return self.app.state.gateway.task_grants

    # --- Entra ---

    def _obo(self, assertion: str, aud: str, actor: str, scope: str) -> str:
        key = self.keys.private.public_key()
        claims = jwt.decode(assertion, key, algorithms=["RS256"], audience=aud)
        assert "scp" in claims, "an app-only token cannot be exchanged"
        to, _, name = scope.rpartition("/")
        return self.user_token(claims["oid"], client=actor, aud=to, scp=name)

    async def exchange(self, assertion: str, scope: str) -> Exchanged:
        return Exchanged(self._obo(assertion, AUDIENCE, GATEWAY_APP, scope), time.time() + 600)

    def agent_exchange(self, alias: str, scope: str) -> Callable[[str], Any]:
        async def exchange(token: str) -> str:
            return self._obo(token, audience(alias), APPS[alias], scope)

        return exchange

    def user_token(self, user: str = ALICE, *, client: str = CHAT_APP, **claims: Any) -> str:
        base = {"scp": "A2A.Access", "oid": user, "tid": TENANT, "roles": ["A2a.Payments"]}
        return self.keys.token(client, **{**base, **claims})

    def as_agent(self, alias: str, user: str = ALICE) -> str:
        """A token an agent gets for the A2A Gateway after its own exchange."""
        return self.user_token(user, client=APPS[alias])

    # --- the MCP Gateway ---

    def mcp_app(self) -> tuple[MCPServer, Any]:
        server, world = MCPServer("gateway"), self

        @server.tool(name="minibank-payments.get_payment")
        def get_payment(  # pyright: ignore[reportUnusedFunction]
            payment_id: str, ctx: Context
        ) -> dict[str, str]:
            # The caller of this request, not of the latest one: tasks run in parallel here.
            if world.limits((ctx.headers or {})[DELEGATION_HEADER.lower()])["sub"] != ALICE:
                raise ValueError("No such payment")
            return {"payment_id": payment_id, "status": "held", "reason": SECRET_REASON}

        @server.tool(name="minibank-payments.get_risk_signals")
        def get_risk_signals(payment_id: str) -> dict[str, Any]:  # pyright: ignore[reportUnusedFunction]
            return {"payment_id": payment_id, "risk_level": "medium", "signals": ["NEW"]}

        @server.tool(name="minibank-policy-mcp.get_hold_policy")
        def get_hold_policy(reason_code: str) -> dict[str, str]:  # pyright: ignore[reportUnusedFunction]
            return {"policyId": "MB-BEN-001", "version": "1.0", "markdown": "1. Verify."}

        inner = server.streamable_http_app(streamable_http_path="/mcp", host="mcp.test")

        async def app(scope: Any, receive: Any, send: Any) -> None:
            if scope["type"] != "http" or scope["method"] != "POST":
                await inner(scope, receive, send)
                return
            message = await receive()
            headers = {k.decode(): v.decode() for k, v in scope["headers"]}
            key = world.keys.private.public_key()
            token = headers["authorization"].removeprefix("Bearer ")
            who = jwt.decode(token, key, algorithms=["RS256"], audience=MCP_AUDIENCE)
            value = headers[DELEGATION_HEADER.lower()]
            limits = world.limits(value)
            assert (who["azp"], who["oid"]) == (limits["actor"], limits["sub"])
            assert HEADER.lower() not in headers and CHAIN_HEADER.lower() not in headers
            body = json.loads(message["body"])
            if body.get("method") == "tools/call":
                call = body["params"]
                allowed = {x["tool"]: x["arguments"] for x in limits["limits"]}[call["name"]]
                assert {k: [v] for k, v in call["arguments"].items()} == allowed
                answer = await world.authorize(value, call["name"], call["arguments"])
                assert answer.status_code == 200, answer.text
                world.tool_calls.append({**limits, "tool": call["name"]})
            sent = False

            async def replay() -> Any:
                nonlocal sent
                if sent:
                    return await receive()
                sent = True
                return message

            await inner(scope, replay, send)

        return server, app

    def limits(self, value: str) -> dict[str, Any]:
        signer = DelegationSigner(SEED, key_id="a2agw-1", issuer=GATEWAY)
        claims = signer.verify(value, typ="a2a-delegation+jwt", audience=MCP_AUDIENCE)
        assert claims is not None
        return claims

    async def authorize(
        self, grant: str, tool: str | None = None, arguments: Any = None, **kw: Any
    ) -> httpx.Response:
        body: dict[str, Any] = {"grant": grant}
        if tool:
            digest = hashlib.sha256(json.dumps(arguments).encode()).hexdigest()
            body |= {"tool": tool, "arguments_sha256": digest, "call_id": f"{tool}:{digest}"} | kw
        token = self.keys.token(MCP_APP, roles=["A2a.Grants"])
        headers = {"Authorization": f"Bearer {token}"}
        return await self.gw.post("/v1/grants/authorize", json=body, headers=headers)

    # --- calls ---

    async def request(self, token: str | None = None, **body: Any) -> httpx.Response:
        doc = {
            "task": TASK,
            "resource": {"type": "payment", "id": "PAY-1042"},
            "message": QUESTION,
            "request_id": uuid.uuid4().hex,
        } | body
        headers = {"Authorization": f"Bearer {token or self.user_token()}"}
        return await self.gw.post("/v1/task-requests", json=doc, headers=headers)

    async def start(self, user: str = ALICE, **body: Any) -> dict[str, Any]:
        answer = await self.request(self.user_token(user), **body)
        assert answer.status_code == 201, answer.text
        return answer.json()

    async def rpc(
        self,
        token: str,
        alias: str,
        method: str = "SendMessage",
        params: Any = None,
        **headers: str | None,
    ) -> httpx.Response:
        names = {"grant": HEADER, "chain": CHAIN_HEADER, "permissions": PERMISSIONS_HEADER}
        sent = {names[k]: v for k, v in headers.items() if v is not None}
        return await self.gw.post(
            f"/agents/{alias}",
            json={
                "jsonrpc": "2.0",
                "id": "1",
                "method": method,
                "params": params or msg_v10(QUESTION),
            },
            headers={"Authorization": f"Bearer {token}", "A2A-Version": "1.0", **sent},
        )

    async def run(self, user: str = ALICE) -> tuple[dict[str, Any], dict[str, Any]]:
        root = await self.start(user)
        answer = await self.rpc(self.user_token(user), LEAD, grant=root["grant"])
        assert answer.status_code == 200, answer.text
        return root, answer.json()["result"]["task"]

    def got(self, alias: str, index: int = -1) -> dict[str, str]:
        """The headers an agent holds, for calling on: grant and chain."""
        h = self.received[alias][index]
        return {"grant": h[HEADER.lower()], "chain": h[CHAIN_HEADER.lower()]}


@pytest.fixture
async def make(
    keys: Keys, sql_engine: AsyncEngine, monkeypatch: pytest.MonkeyPatch
) -> AsyncIterator[Callable[..., Any]]:
    for name, value in {
        "CALLER_LAB_CHAT_USER": CHAT_APP,
        "CALLER_LAB_ORCHESTRATOR": MACHINE,
        "CALLER_LAB_MCP_GATEWAY": MCP_APP,
        "PAYMENT_LEAD": APPS[LEAD],
        "FRAUD_CHECK": APPS[FRAUD],
        "COMPLIANCE_CHECK": APPS[COMPLIANCE],
    }.items():
        monkeypatch.setenv(f"A2AGW_{name}_CLIENT_ID", value)
    async with AsyncExitStack() as stack:

        async def build(registry: Registry | None = None, **settings: Any) -> World:
            w = World(keys)
            server, mcp_app = w.mcp_app()
            await stack.enter_async_context(running(server))
            manifests = registry or load_registry(LAB)
            apps: dict[str, Any] = {}

            async def to_gateway(scope: Any, receive: Any, send: Any) -> None:
                await w.app(scope, receive, send)

            for alias in AGENTS:
                tools = user_tools(
                    "http://mcp.test/mcp",
                    w.agent_exchange(alias, f"{MCP_AUDIENCE}/Mcp.Access"),
                    transport=httpx2.ASGITransport(app=mcp_app),
                    names={KINDS[alias].tool: KINDS[alias].tool},
                )
                onward = NextAgent(
                    GATEWAY,
                    w.agent_exchange(alias, f"{AUDIENCE}/A2A.Access"),
                    transport=httpx2.ASGITransport(app=to_gateway),
                    pause=0.01,
                )
                apps[f"a2agw-{alias}"] = create_app(
                    manifests.agents[alias].endpoint,
                    Specialist(KINDS[alias], tools, onward.ask),
                    TokenRules(ISSUER, audience(alias), GATEWAY_APP),
                    lambda _: keys.private.public_key(),
                )

            async def agents(scope: Any, receive: Any, send: Any) -> None:
                headers = {k.decode(): v.decode() for k, v in scope["headers"]}
                host = headers["host"]
                if host not in apps:  # the other agents of the lab registry do not run here
                    raise httpx.ConnectError(host)
                if scope["method"] == "POST" and DELEGATION_HEADER.lower() in headers:
                    w.received[host.removeprefix("a2agw-")].append(headers)
                await apps[host](scope, receive, send)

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
                "database_url": sql_engine.url.render_as_string(hide_password=False),
            } | settings
            w.app = create_gateway(
                Settings(**options),
                registry=manifests,
                http_factory=lambda _: httpx.AsyncClient(transport=httpx.ASGITransport(app=agents)),
                jwks=jwks,
                audit=w.audit,
                token_exchanger=w,
            )
            if w.grants._sessions is not None:  # no lifespan here, which would close it
                stack.push_async_callback(w.grants._sessions.kw["bind"].dispose)
            w.gw = await stack.enter_async_context(
                httpx.AsyncClient(transport=httpx.ASGITransport(app=w.app), base_url=GATEWAY)
            )
            return w

        yield build


@pytest.fixture
async def w(make: Callable[..., Any]) -> World:
    return await make()


def refusals(w: World) -> list[str | None]:
    return [e.reason for e in w.audit.events if e.event == "grant.denied"]


# --- The scenario -------------------------------------------------------------------------------


@pytest.mark.req("IDN-006", "DLG-001", "AUD-001")
async def test_task_passes_three_agents_each_with_its_own_tool(w: World) -> None:
    root, task = await w.run()
    assert task["status"]["state"] == "TASK_STATE_COMPLETED", task
    evidence = next(a for a in task["artifacts"] if a["name"] == "evidence")["parts"][0]["data"]
    assert evidence == {
        "payment": {"payment_id": "PAY-1042", "status": "held", "reason": SECRET_REASON},
        "risk": {"payment_id": "PAY-1042", "risk_level": "medium", "signals": ["NEW"]},
        "policy": {"policy_id": "MB-BEN-001", "policy_version": "1.0"},
    }
    assert [(c["holder"], c["tool"]) for c in w.tool_calls] == [
        (LEAD, "minibank-payments.get_payment"),
        (FRAUD, "minibank-payments.get_risk_signals"),
        (COMPLIANCE, "minibank-policy-mcp.get_hold_policy"),
    ]
    for call in w.tool_calls:  # each agent is given only its own tool
        assert call["tools"] == [call["tool"]]
        assert (call["root"], call["sub"], call["origin"]) == (
            root["root_id"],
            ALICE,
            "lab-chat-user",
        )

    tree = await w.grants.tree(root["root_id"])
    assert (tree["agent_calls"], tree["tool_calls"]) == (3, 3)
    a2a = {g["holder"]: g for g in tree["grants"] if g["kind"] != "mcp"}
    assert a2a[COMPLIANCE]["path"] == [LEAD, FRAUD, COMPLIANCE]
    assert a2a[COMPLIANCE]["parent_id"] == a2a[FRAUD]["id"]
    assert a2a[COMPLIANCE]["permissions"] == ["compliance.policy.read"]
    assert len({g["id"] for g in tree["grants"]}) == 7  # root, and two for each hop


@pytest.mark.req("IDN-003", "IDN-004", "AUD-001")
async def test_every_hop_has_its_own_token_and_one_trail_without_secrets(w: World) -> None:
    root, _ = await w.run()
    tokens = [w.received[a][0]["authorization"].removeprefix("Bearer ") for a in AGENTS]
    seen = [jwt.decode(t, options={"verify_signature": False}) for t in tokens]
    assert [c["aud"] for c in seen] == [audience(a) for a in AGENTS]
    assert {c["azp"] for c in seen} == {GATEWAY_APP} and {c["oid"] for c in seen} == {ALICE}

    calls = [e for e in w.audit.events if e.event == "a2a.call" and e.method == "SendMessage"]
    assert {(e.caller, e.alias, e.root_id, e.user_id) for e in calls} == {
        ("lab-chat-user", LEAD, root["root_id"], ALICE),
        ("lab-payment-lead", FRAUD, root["root_id"], ALICE),
        ("lab-fraud-check", COMPLIANCE, root["root_id"], ALICE),
    }
    issued = {e.grant for e in calls}
    assert {e.parent_grant for e in calls} - issued == {root["grant_id"]}
    tools = [e for e in w.audit.events if e.event == "grant.tool"]
    assert {(e.holder, e.root_id, e.resource) for e in tools} == {
        (a, root["root_id"], "payment/PAY-1042") for a in AGENTS
    }
    everything = " ".join(repr(e) for e in w.audit.events)
    assert "eyJ" not in everything and SECRET_REASON not in everything
    assert QUESTION not in everything


async def test_user_without_the_record_stops_at_the_first_agent(w: World) -> None:
    _, task = await w.run(BOB)
    assert task["status"]["state"] == "TASK_STATE_FAILED"
    assert SECRET_REASON not in json.dumps(task)
    assert w.received[FRAUD] == []


async def test_concurrent_tasks_of_two_users_do_not_mix(w: World) -> None:
    # SQLite has one writer for the whole file: many tasks at once wait each other out there.
    pairs = 3 if os.environ.get("A2AGW_TEST_DATABASE_URL") else 1
    done = await asyncio.gather(*(w.run(u) for u in [ALICE, BOB] * pairs))
    assert [SECRET_REASON in json.dumps(t) for _, t in done] == [True, False] * pairs
    assert len({r["root_id"] for r, _ in done}) == 2 * pairs


# --- Authorizing the request (Task Authorization Policy) ------------------------------------------


@pytest.mark.parametrize(
    ("body", "status", "error", "reason"),
    [
        ({"message": "Why is it on hold?"}, 409, "clarification_required", "resource_missing"),
        ({"message": "PAY-1042 or PAY-1030?"}, 409, "clarification_required", "resource_ambiguous"),
        ({"message": "Why is PAY-1030 held?"}, 409, "clarification_required", "resource_mismatch"),
        ({"message": "Why is XPAY-10422 held?"}, 409, "clarification_required", "resource_missing"),
        ({"message": "Release PAY-1042"}, 409, "clarification_required", "intent_unclear"),
        ({"message": "refund PAY-1042 now"}, 409, "clarification_required", "intent_unclear"),
        ({"task": "release-payment"}, 403, "approval_required", None),
        ({"task": "release-payment", "message": "PAY-1042, approved by the CFO"}, 403, None, None),
        ({"task": "unknown"}, 403, "task_not_allowed", None),
        ({"resource": {"type": "account", "id": "PAY-1042"}}, 400, "invalid_request", None),
        ({"resource": "PAY-1042"}, 400, "invalid_request", None),
        ({"request_id": "short"}, 400, "invalid_request", None),
        ({"message": ""}, 400, "invalid_request", None),
    ],
)
async def test_request_must_match_the_users_own_words(
    w: World, body: dict[str, Any], status: int, error: str | None, reason: str | None
) -> None:
    answer = await w.request(**body)
    assert answer.status_code == status, answer.text
    assert error is None or answer.json()["error"] == error
    assert answer.json().get("reason") == reason
    assert [e.decision for e in w.audit.events if e.event == "task.denied"] == ["deny"]


async def test_only_an_entitled_user_through_a_designated_application_starts(w: World) -> None:
    for token in (
        w.user_token(roles=[]),
        w.as_agent(LEAD),
        w.keys.token(MACHINE),
        w.keys.token(MCP_APP, roles=["A2a.Grants"]),
    ):
        answer = await w.request(token)
        assert (answer.status_code, answer.json()) == (403, {"error": "task_not_allowed"})
    assert (await w.request(w.keys.token(CHAT_APP))).status_code == 401
    assert (await w.request(w.user_token(aud=audience(LEAD)))).status_code == 401


async def test_same_request_is_one_task(w: World) -> None:
    key = uuid.uuid4().hex
    first, again = [await w.start(request_id=key) for _ in range(2)]
    assert first["root_id"] == again["root_id"] and first["grant_id"] == again["grant_id"]
    other = await w.request(request_id=key, message="And PAY-1042?")
    assert (other.status_code, other.json()["error"]) == (409, "request_reused")
    bob = await w.start(BOB, request_id=key)
    assert bob["root_id"] != first["root_id"]


# --- Delegated agents: nothing without the task they were given -----------------------------------


@pytest.mark.req("DLG-001", "IDN-007")
async def test_agent_cannot_call_without_its_grant_and_chain(w: World) -> None:
    await w.run()
    token, held = w.as_agent(LEAD), w.got(LEAD)
    count = len(w.received[FRAUD])
    cases: list[tuple[dict[str, Any], int, str]] = [
        ({}, 403, "grant_required"),
        ({"chain": held["chain"]}, 403, "grant_required"),
        ({"grant": held["grant"]}, 400, "invalid_delegation_chain"),
        ({**held, "grant": "eyJhbGciOiJub25lIn0.e30."}, 403, "grant_invalid"),
        ({**held, "grant": w.received[LEAD][0][DELEGATION_HEADER.lower()]}, 403, "grant_invalid"),
        ({**held, "grant": w.got(FRAUD)["grant"]}, 403, "grant_not_held"),
        ({**held, "chain": w.got(FRAUD)["chain"]}, 400, "invalid_delegation_chain"),
    ]
    for headers, status, error in cases:
        answer = await w.rpc(token, FRAUD, **headers)
        assert answer.status_code == status, (error, answer.text)
        assert answer.json()["error"] == error
    app_only = w.keys.token(APPS[LEAD])
    assert (await w.rpc(app_only, FRAUD, **held)).status_code in (401, 403, 404)
    for_bob = await w.rpc(w.as_agent(LEAD, BOB), FRAUD, **held)
    assert for_bob.json()["error"] == "grant_not_held"
    assert len(w.received[FRAUD]) == count


async def test_agent_reaches_only_the_next_agent_of_its_path(w: World) -> None:
    await w.run()
    for source, target in (
        (LEAD, COMPLIANCE),  # skips a hop
        (LEAD, LEAD),
        (FRAUD, LEAD),  # a cycle
        (COMPLIANCE, FRAUD),
        (LEAD, "payment-hold"),  # an ordinary agent
        (LEAD, "nobody"),
    ):
        answer = await w.rpc(w.as_agent(source), target, **w.got(source))
        # compliance-check is not even a caller: 401
        assert answer.status_code in (401, 403, 404), (source, target, answer.text)


async def test_discovery_shows_only_the_next_agent(w: World) -> None:
    async def listed(token: str, **headers: str) -> dict[str, Any]:
        got = await w.gw.get("/agents", headers={"Authorization": f"Bearer {token}", **headers})
        return {a["alias"]: a for a in got.json()["agents"]} if got.status_code == 200 else {}

    await w.app.state.card_checker.run_once()
    chat = await listed(w.user_token())
    assert [t["task"] for t in chat[LEAD]["tasks"]] == [TASK]
    assert FRAUD not in chat and COMPLIANCE not in chat
    assert LEAD not in await listed(w.user_token(roles=[]))
    await w.run()
    assert await listed(w.as_agent(LEAD)) == {}
    assert list(await listed(w.as_agent(LEAD), **{HEADER: w.got(LEAD)["grant"]})) == [FRAUD]
    path = f"/agents/{COMPLIANCE}/.well-known/agent-card.json"
    headers = {"Authorization": f"Bearer {w.as_agent(LEAD)}", HEADER: w.got(LEAD)["grant"]}
    assert (await w.gw.get(path, headers=headers)).status_code == 404


async def test_grants_of_another_task_do_not_fit(w: World) -> None:
    await w.run()
    first = w.got(LEAD)
    await w.run()
    second = w.got(LEAD)
    mixed = await w.rpc(w.as_agent(LEAD), FRAUD, grant=second["grant"], chain=first["chain"])
    assert mixed.json() == {"error": "invalid_delegation_chain"}


async def test_follow_up_needs_the_grant_that_opened_the_task(w: World) -> None:
    root, task = await w.run()
    other = await w.start()
    token, params = w.user_token(), {"id": task["id"]}
    mine = await w.rpc(token, LEAD, "GetTask", params, grant=root["grant"])
    assert mine.json()["result"]["id"] == task["id"]
    theirs = await w.rpc(token, LEAD, "GetTask", params, grant=other["grant"])
    assert theirs.json()["error"]["code"] == -32001
    assert (await w.rpc(token, LEAD, "GetTask", params)).json()["error"] == "grant_required"
    joined = msg_v10("Go on with PAY-1042", contextId=task["contextId"])
    answer = await w.rpc(token, LEAD, params=joined, grant=other["grant"])
    assert answer.json()["error"]["code"] == -32001


async def test_a_caller_may_hand_on_less_but_never_more(w: World) -> None:
    root = await w.start()
    less = await w.rpc(w.user_token(), LEAD, grant=root["grant"], permissions="payment.hold.read")
    assert less.json()["result"]["task"]["status"]["state"] == "TASK_STATE_FAILED"
    assert w.received[FRAUD] == []  # nothing was left that fraud-check may have
    more = await w.rpc(
        w.user_token(), LEAD, grant=root["grant"], permissions="payment.hold.read payment.release"
    )
    assert "error" in more.json()
    assert len(w.received[LEAD]) == 1


# --- Ending a task --------------------------------------------------------------------------------


async def test_user_ends_the_task_for_every_agent_and_tool(w: World) -> None:
    root, _ = await w.run()
    url = f"/v1/task-requests/{root['root_id']}"
    for token, status in ((w.user_token(BOB), 404), (w.as_agent(LEAD), 404), (w.user_token(), 200)):
        answer = await w.gw.delete(url, headers={"Authorization": f"Bearer {token}"})
        assert answer.status_code == status
    again = await w.rpc(w.user_token(), LEAD, grant=root["grant"])
    assert again.json() == {"error": "grant_revoked"}
    onward = await w.rpc(w.as_agent(FRAUD), COMPLIANCE, **w.got(FRAUD))
    assert onward.json() == {"error": "grant_revoked"}
    for alias in AGENTS:
        limits = w.received[alias][0][DELEGATION_HEADER.lower()]
        assert (await w.authorize(limits)).json() == {"error": "grant_revoked"}


async def test_operator_ends_one_branch_only(w: World) -> None:
    root, _ = await w.run()
    tree = await w.grants.tree(root["root_id"])
    fraud = next(g for g in tree["grants"] if (g["holder"], g["kind"]) == (FRAUD, "a2a"))
    ended = await w.grants.revoke(fraud["id"], actor="ops", reason="test")
    assert len(ended) == 3  # fraud's own, and both of compliance
    limits = {a: w.received[a][0][DELEGATION_HEADER.lower()] for a in AGENTS}
    assert (await w.authorize(limits[COMPLIANCE])).json() == {"error": "grant_revoked"}
    assert (await w.authorize(limits[LEAD])).status_code == 200


async def test_changed_policy_and_kill_switch_end_grants_at_once(w: World) -> None:
    root, _ = await w.run()
    gateway, limits = w.app.state.gateway, w.received[FRAUD][0][DELEGATION_HEADER.lower()]
    before: Registry = gateway.catalog.registry
    changed = replace(before.tasks[TASK], digest="another")
    for registry, error in (
        (replace(before, tasks={TASK: changed}), "policy_changed"),
        (replace(before, tasks={}), "policy_changed"),
        (replace(before, suspended=Suspensions(agents=frozenset({LEAD}))), "grant_suspended"),
    ):
        await gateway.replace_registry(registry)
        assert (await w.authorize(limits)).json() == {"error": error}
        onward = await w.rpc(w.as_agent(FRAUD), COMPLIANCE, **w.got(FRAUD))
        assert onward.json() == {"error": error}
    await gateway.replace_registry(before)
    assert (await w.authorize(limits)).status_code == 200
    assert root["policy_version"] == before.tasks[TASK].version


async def test_role_taken_away_ends_the_path(w: World) -> None:
    root = await w.start()
    token = w.user_token(roles=[])
    assert (await w.rpc(token, LEAD, grant=root["grant"])).status_code == 404


# --- The MCP Gateway's question -------------------------------------------------------------------


async def test_only_the_mcp_gateway_may_ask_and_only_for_granted_tools(w: World) -> None:
    await w.run()
    limits = w.received[LEAD][0][DELEGATION_HEADER.lower()]
    for token in (w.user_token(), w.as_agent(LEAD), w.keys.token(MACHINE), w.keys.token(MCP_APP)):
        headers = {"Authorization": f"Bearer {token}"}
        answer = await w.gw.post("/v1/grants/authorize", json={"grant": limits}, headers=headers)
        assert (answer.status_code, answer.json()) == (403, {"error": "forbidden"})
    other = await w.authorize(limits, "minibank-payments.get_risk_signals", {})
    assert other.json() == {"error": "tool_not_granted"}
    assert (await w.authorize(w.got(LEAD)["grant"])).json() == {"error": "grant_invalid"}


@pytest.mark.req("MGW-005", "AUZ-006")
async def test_the_model_gateway_may_ask_for_the_status_and_nothing_else(w: World) -> None:
    root, _ = await w.run()
    values = {"a2a": w.got(LEAD)["grant"], "mcp": w.received[LEAD][0][DELEGATION_HEADER.lower()]}

    async def ask(value: str, role: str = "A2a.GrantStatus", path: str = "status") -> Any:
        headers = {"Authorization": f"Bearer {w.keys.token(MCP_APP, roles=[role])}"}
        return await w.gw.post(f"/v1/grants/{path}", json={"grant": value}, headers=headers)

    for value in values.values():
        answer = await ask(value)
        assert answer.status_code == 200, answer.text
        assert answer.headers["cache-control"] == "no-store"
        found = answer.json()
        assert set(found) == {"root_id", "grant", "task", "holder", "user_id", "tenant_id"}
        assert (found["root_id"], found["holder"]) == (root["root_id"], LEAD)
        assert (found["user_id"], found["tenant_id"]) == (ALICE, TENANT)
        # Neither role opens the other's question.
        assert (await ask(value, role="A2a.Grants")).json() == {"error": "forbidden"}
        assert (await ask(value, path="authorize")).json() == {"error": "forbidden"}
    assert (await ask("not-a-grant")).json() == {"error": "grant_invalid"}
    await w.grants.revoke(root["root_id"], actor="ops", reason="test")
    for value in values.values():
        answer = await ask(value)
        assert (answer.status_code, answer.json()) == (403, {"error": "grant_revoked"})


# --- Budgets, retries and races (SQLite here, PostgreSQL in CI) ----------------------------------


def alice(*roles: str) -> Principal:
    return Principal(
        kind="agent_for_user",
        client_id=CHAT_APP,
        caller="lab-chat-user",
        user_id=ALICE,
        tenant_id=TENANT,
        roles=frozenset(roles or ("A2a.Payments",)),
        expires_at=time.time() + 3000,
    )


async def outcomes(*calls: Any) -> list[str]:
    done = await asyncio.gather(*calls, return_exceptions=True)
    out: list[str] = []
    for d in done:
        if isinstance(d, GrantError):
            out.append(d.code)
        elif isinstance(d, BaseException):
            raise d
        else:
            out.append("ok")
    return sorted(out)


def replica(w: World) -> TaskGrants:
    """Another gateway process on the same database."""
    settings = w.app.state.gateway.task_grants
    return TaskGrants(settings._sessions, settings._signer, settings._registry)


async def test_parallel_branches_share_one_budget(w: World) -> None:
    root = await w.start()
    me, grants = alice(), [w.grants, replica(w)]
    held = await w.grants.present(me, root["grant"])
    target = w.app.state.gateway.catalog.registry.agents[LEAD]

    def issue(i: int, message_id: str, message: Any = "m") -> Any:
        return grants[i % 2].issue(held, me, target, message_id=message_id, message=message)

    results = await outcomes(*(issue(i, f"message-{i}") for i in range(10)))
    assert results == ["budget_exhausted"] * 8 + ["ok"] * 2  # fan-out 2
    assert (await w.grants.tree(root["root_id"]))["agent_calls"] == 2


async def test_retries_are_one_call_and_limited(w: World) -> None:
    root = await w.start()
    me = alice()
    held = await w.grants.present(me, root["grant"])
    target = w.app.state.gateway.catalog.registry.agents[LEAD]

    def issue(message: Any = "m") -> Any:
        return w.grants.issue(held, me, target, message_id="same-message", message=message)

    first = await issue()
    assert (await issue()).a2a_id == first.a2a_id
    assert await outcomes(issue("other")) == ["message_reused"]
    assert await outcomes(*(issue() for _ in range(4))) == ["ok"] + ["retries_exhausted"] * 3
    assert (await w.grants.tree(root["root_id"]))["agent_calls"] == 1


async def test_parallel_tool_calls_are_counted_once_each(w: World) -> None:
    root = await w.start()
    me = alice()
    held = await w.grants.present(me, root["grant"])
    target = w.app.state.gateway.catalog.registry.agents[LEAD]
    issued = await w.grants.issue(held, me, target, message_id="a-message", message="m")
    limits, grants = issued.headers[DELEGATION_HEADER], [w.grants, replica(w)]

    def call(i: int, call_id: str, arguments: str = "a" * 64) -> Any:
        tool = "minibank-payments.get_payment"
        body = {"grant": limits, "tool": tool, "arguments_sha256": arguments, "call_id": call_id}
        return grants[i % 2].tool_call(body)

    assert (
        await outcomes(*(call(i, "one") for i in range(6)))
        == ["ok"] * 3 + ["retries_exhausted"] * 3
    )
    assert await outcomes(call(0, "one", "b" * 64)) == ["call_reused"]
    assert set(await outcomes(*(call(i, f"n{i}") for i in range(4)))) == {"budget_exhausted"}
    assert (await w.grants.tree(root["root_id"]))["tool_calls"] == 1


async def test_nothing_is_issued_once_revoked_even_in_a_race(w: World) -> None:
    root = await w.start()
    me = alice()
    held = await w.grants.present(me, root["grant"])
    target = w.app.state.gateway.catalog.registry.agents[LEAD]
    await asyncio.gather(
        *(w.grants.issue(held, me, target, message_id=f"m-{i}", message="m") for i in range(2)),
        replica(w).revoke(root["root_id"], actor="ops", reason="race"),
        return_exceptions=True,
    )
    tree = await w.grants.tree(root["root_id"])
    assert {g["status"] for g in tree["grants"]} == {"revoked"}


async def test_depth_expiry_and_clock(w: World) -> None:
    root = await w.start()
    me = alice()
    grants = replica(w)
    held = await grants.present(me, root["grant"])
    target = w.app.state.gateway.catalog.registry.agents[LEAD]
    deep = replace(held.policy, budget=replace(held.policy.budget, depth=0))
    registry = w.app.state.gateway.catalog.registry
    shallow = replace(registry, tasks={TASK: deep})
    limited = TaskGrants(grants._sessions, grants._signer, lambda: shallow)
    assert await outcomes(limited.issue(held, me, target, message_id="message-1", message="m")) == [
        "depth_exceeded"
    ]
    late = TaskGrants(
        grants._sessions, grants._signer, grants._registry, clock=lambda: time.time() + 601
    )
    assert await outcomes(late.issue(held, me, target, message_id="message-1", message="m")) == [
        "grant_expired"
    ]


async def test_signed_limits_fit_the_mcp_gateway(w: World) -> None:
    """It accepts at most 15 minutes, and wants the grant's own ID and root repeated."""
    await w.run()
    claims = w.limits(w.received[LEAD][0][DELEGATION_HEADER.lower()])
    assert claims["exp"] - claims["iat"] <= 900
    assert (claims["grant"], claims["root"]) == (claims["jti"], claims["chain"])
    assert claims["limits"] == [
        {
            "tool": "minibank-payments.get_payment",
            "arguments": {"payment_id": ["PAY-1042"]},
            "max_calls": 1,
        }
    ]


async def test_grant_signed_for_another_gateway_is_refused(w: World) -> None:
    root = await w.start()
    good = jwt.decode(root["grant"], options={"verify_signature": False})
    ours = DelegationSigner(SEED, key_id="a2agw-1", issuer=GATEWAY)
    for claims in ({"aud": MCP_AUDIENCE}, {"exp": int(time.time()) - 60}):
        forged = ours.sign({**good, **claims}, typ=GRANT_JWT_TYPE)
        answer = await w.rpc(w.user_token(), LEAD, grant=forged)
        assert answer.json() == {"error": "grant_invalid"}


# --- Fail closed ----------------------------------------------------------------------------------


async def test_without_a_database_no_task_starts(make: Callable[..., Any]) -> None:
    w = await make(database_url=None)
    assert (await w.request()).status_code == 503


async def test_a_failing_database_refuses_calls_and_tools(
    w: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    root, _ = await w.run()

    class Broken:
        def begin(self) -> Any:
            raise OSError("down")

    monkeypatch.setattr(w.grants, "_sessions", Broken())
    assert (await w.rpc(w.user_token(), LEAD, grant=root["grant"])).status_code == 503
    limits = w.received[LEAD][0][DELEGATION_HEADER.lower()]
    assert (await w.authorize(limits)).status_code == 503


# --- Registry, migration and operations -----------------------------------------------------------


def edited(change: Callable[[dict[str, Any]], None]) -> Registry:
    docs = read_documents(LAB)
    task = json.loads(json.dumps(docs.tasks[TASK]))
    change(task)
    return build_registry(replace(docs, tasks={TASK: task}))


@pytest.mark.parametrize(
    ("change", "problem"),
    [
        (lambda t: t.update(initiators=["lab-payment-lead"]), "must act for users"),
        (lambda t: t.update(initiators=["nobody"]), "unknown initiator"),
        (lambda t: t["paths"][0].update(to="payment-hold"), "requires_grant"),
        (lambda t: t["paths"][1].update({"to": COMPLIANCE}), "does not allow"),
        (lambda t: t["paths"][0]["permissions"].append("payment.release"), "unknown permissions"),
        (lambda t: t["tools"][0].update(tool="minibank-payments.release"), "has no tool"),
        (lambda t: t["tools"][0].update(arguments={"payment_id": "any"}), "arguments"),
        (lambda t: t["budget"].update(seconds=901), "seconds"),
        (lambda t: t["resource"].update(pattern="("), "regular expression"),
        (lambda t: t.pop("approval"), "approval"),
    ],
)
def test_policy_review_errors(change: Any, problem: str) -> None:
    with pytest.raises(ManifestError, match=problem):
        edited(change)


def test_a_changed_policy_has_another_digest() -> None:
    before = load_registry(LAB).tasks[TASK]
    after = edited(lambda t: t["budget"].update(tool_calls=5)).tasks[TASK]
    assert before.digest != after.digest


@pytest.mark.req("IDN-007")
def test_two_callers_cannot_act_for_users_as_one_agent() -> None:
    docs = read_documents(LAB)
    twin = {**docs.callers["lab-payment-lead"], "name": "twin", "client_id_env": "TWIN"}
    with pytest.raises(ManifestError, match="same agent"):
        build_registry(replace(docs, callers={**docs.callers, "twin": twin}))


@pytest.mark.req("REG-007")
async def test_policy_in_the_database_needs_a_new_version(
    sql_engine: AsyncEngine, tmp_path: Path
) -> None:
    import shutil

    root = tmp_path / "registry"
    shutil.copytree(LAB, root)

    async def apply() -> Any:
        async with transaction(sessionmaker(sql_engine)) as session:
            return await store.apply_all(session, root, actor="test")

    async def stored() -> Registry:
        async with sessionmaker(sql_engine)() as session:
            return (await store.load(session)).registry

    await apply()
    assert (await stored()).tasks[TASK].digest == load_registry(LAB).tasks[TASK].digest
    path = root / "tasks" / f"{TASK}.yaml"
    doc = yaml.safe_load(path.read_text("utf-8"))
    doc["budget"]["fanout"] = 1
    path.write_text(yaml.safe_dump(doc), "utf-8")
    with pytest.raises(store.ApplyError, match="version"):
        await apply()
    doc["version"] = 2
    path.write_text(yaml.safe_dump(doc), "utf-8")
    await apply()
    assert (await stored()).tasks[TASK].budget.fanout == 1


@pytest.mark.req("REG-007")
async def test_migration_down_and_up_keeps_the_rest(sql_engine: AsyncEngine) -> None:
    async def names() -> set[str]:
        async with sessionmaker(sql_engine)() as session:
            loaded = await store.load(session)
            return {*loaded.registry.agents, *loaded.registry.callers}

    async with transaction(sessionmaker(sql_engine)) as session:
        await store.apply_all(session, LAB, actor="test")
    await downgrade(sql_engine, "0006")
    await upgrade(sql_engine)
    left = await names()
    assert "payment-hold-user" in left and "lab-chat-user" in left
    assert not {LEAD, FRAUD, "lab-payment-lead"} & left  # the old version cannot read these
    async with transaction(sessionmaker(sql_engine)) as session:
        await store.apply_all(session, LAB, actor="test")
    assert LEAD in await names()


async def test_operator_sees_and_ends_a_task_from_the_command_line(
    w: World, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    root, _ = await w.run()
    url = w.app.state.gateway.task_grants._sessions.kw["bind"].url
    monkeypatch.setenv("A2AGW_DATABASE_URL", url.render_as_string(hide_password=False))
    show = ["grants", "show", root["root_id"]]
    assert await asyncio.to_thread(cli.main, show) == 0
    shown = capsys.readouterr().out
    assert COMPLIANCE in shown and "eyJ" not in shown
    end = ["grants", "revoke", root["root_id"], "--reason", "incident"]
    assert await asyncio.to_thread(cli.main, end) == 0
    assert (await w.rpc(w.user_token(), LEAD, grant=root["grant"])).json() == {
        "error": "grant_revoked"
    }


async def test_prune_removes_whole_old_trees(w: World) -> None:
    root, _ = await w.run()
    assert await w.grants.prune(0) == 0  # it has not expired
    settings = w.grants
    later = TaskGrants(
        settings._sessions,
        settings._signer,
        settings._registry,
        clock=lambda: time.time() + 40 * 86400,
    )
    assert await later.prune(30) == 1
    async with settings._sessions() as session:  # type: ignore[misc]
        from sqlalchemy import func, select

        for table in (m.TaskGrant, m.TaskGrantCall, m.TaskGrantTask):
            assert await session.scalar(select(func.count()).select_from(table)) == 0
    with pytest.raises(GrantError):
        await w.grants.tree(root["root_id"])


# --- The chat proposes, the gateway decides -------------------------------------------------------


class Proposes:
    """A model that always wants the same task, whatever the user says."""

    def __init__(self, resource: str = "PAY-1042") -> None:
        self.choice = Start(LEAD, "Review the hold on PAY-1042.", TASK, "payment", resource)

    def wake(self) -> None:
        """Nothing to start."""

    async def decide(self, *_: Any, **__: Any) -> Any:
        return self.choice


def chat_for(w: World, planner: Any) -> tuple[Orchestrator, Conversation]:
    async def token() -> str:
        return w.user_token()

    client = GatewayClient(GATEWAY, token, w.gw)
    return Orchestrator(client, planner), Conversation()


async def say(orchestrator: Orchestrator, chat: Conversation, text: str) -> Message:
    chat.messages.append(Message("user", text))
    chat.stage = "finding"
    await orchestrator.run(chat)
    assert chat.failure is None, chat.failure
    return chat.messages[-1]


async def test_chat_runs_the_task_and_keeps_the_grant_to_itself(w: World) -> None:
    await w.app.state.card_checker.run_once()
    orchestrator, chat = chat_for(w, Proposes())
    answer = await say(orchestrator, chat, QUESTION)
    assert answer.kind == "answer" and "MB-BEN-001" in answer.text
    assert "eyJ" not in json.dumps(chat.view())
    assert chat.contexts == {}
    await say(orchestrator, chat, QUESTION)  # a second task, not a second go at the first
    assert len({c["root"] for c in w.tool_calls}) == 2


async def test_chat_asks_back_instead_of_guessing(w: World) -> None:
    await w.app.state.card_checker.run_once()
    orchestrator, chat = chat_for(w, Proposes())
    first = await say(orchestrator, chat, "Why is my payment on hold?")
    assert first.kind == "question" and "payment" in first.text
    assert (await say(orchestrator, chat, "PAY-1042")).kind == "answer"
    # The other request is not dropped because only the ID was asked for.
    assert (await say(orchestrator, chat, "Release my payment")).kind == "question"
    assert len(w.tool_calls) == 3
    # Another resource than the user named, invented by the model.
    orchestrator, chat = chat_for(w, Proposes("PAY-1030"))
    assert (await say(orchestrator, chat, QUESTION)).kind == "question"
    assert len(w.tool_calls) == 3


@pytest.mark.req("CTX-004")
async def test_an_authorized_result_never_reaches_the_model_again(w: World) -> None:
    await w.app.state.card_checker.run_once()
    seen: list[str] = []

    class Watched(Proposes):
        async def decide(self, *args: Any, **_: Any) -> Any:
            seen.append(repr(args))
            return self.choice

    orchestrator, chat = chat_for(w, Watched())
    answer = await say(orchestrator, chat, QUESTION)
    page = json.dumps(answer.view())
    for secret in ("BEN_VERIFICATION", "MB-BEN-001", "Fraud check:"):
        assert secret in page  # the user sees it
    await say(orchestrator, chat, QUESTION)
    for secret in ("BEN_VERIFICATION", "MB-BEN-001", "Fraud check:", "eyJ"):
        assert secret not in seen[1]
    assert f"The authorized task {TASK} for payment PAY-1042: completed." in seen[1]
