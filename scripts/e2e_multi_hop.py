"""End-to-end proof of one task across several agents (ADR 0016), on this machine.

    chat orchestrator -> payment-lead -> fraud-check -> compliance-check
    every hop through the A2A Gateway; each agent's one tool through the MCP Gateway

Real parts, each in its own process over HTTP: A2A Gateway with a database, the three agents, MCP
Gateway, the payment server and the policy server; the chat's orchestrator runs in this process.
Stand-ins: Entra, the chat's model, and MCP Gateway's policy engine (the test double of its Rego
baseline). A recorder in front of each agent keeps the headers it receives: what a compromised
agent would hold. Nothing leaves localhost; no Azure is used.

    uv run python scripts/e2e_multi_hop.py --mcp-gateway ../mcp-gateway [--out trace.json]
        [--database-url postgresql+asyncpg://...]     default: a SQLite file
"""

from __future__ import annotations

import argparse
import asyncio
import base64
import json
import os
import subprocess
import sys
import tempfile
import textwrap
import uuid
from http.server import BaseHTTPRequestHandler
from pathlib import Path
from typing import Any, ClassVar

import e2e_user_identity as one_hop
import httpx
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from cryptography.hazmat.primitives.serialization import Encoding, NoEncryption, PrivateFormat
from e2e_context import database_in, managed_context
from e2e_user_identity import (
    A2A_APP,
    A2A_AUD,
    ALICE,
    BOB,
    CAROL,
    CHAT,
    MACHINE,
    MCP_APP,
    MCP_AUD,
    PAY_AUD,
    ROOT,
    TENANT,
    Checks,
    Entra,
    evidence,
    free_ports,
    serve,
    token,
    venv_python,
    wait_for,
)

sys.path.insert(0, str(ROOT / "agents"))
AGENTS = ("payment-lead", "fraud-check", "compliance-check")
LEAD, FRAUD, COMPLIANCE = AGENTS
QUESTION = "Why is PAY-1042 on hold?"
GRANT, CHAIN, LIMITS = "a2a-gateway-grant", "a2a-gateway-chain", "a2a-gateway-delegation"
TOOLS = {
    LEAD: ("minibank-payments.get_payment", {"payment_id": "PAY-1042"}),
    FRAUD: ("minibank-payments.get_risk_signals", {"payment_id": "PAY-1042"}),
    COMPLIANCE: ("minibank-policy-mcp.get_hold_policy", {"reason_code": "BEN_VERIFICATION"}),
}


def app_of(alias: str) -> str:
    return f"{alias}-app"


# --- The programs; settings arrive as JSON in E2E -------------------------------------------------

A2A_GATEWAY = """
import json, os
from dataclasses import replace
from pathlib import Path
import uvicorn
from pydantic import SecretStr
from a2agw.app import create_app
from a2agw.config import Settings
from a2agw.identity.on_behalf_of import EntraOnBehalfOf
from a2agw.registry.manifests import load_registry
c = json.loads(os.environ["E2E"])
registry = load_registry(Path("deploy/lab/registry"))
agents = {a: replace(registry.agents[a], endpoint=u, card_url=u + ".well-known/agent-card.json",
                     card_sha256=c["pins"][a]) for a, u in c["agents"].items()}
registry = replace(registry, agents=agents)
async def proof(): return "proof-of-a2a-app"
app = create_app(
    Settings(public_url=c["a2a"], issuer=c["issuer"], jwks_url=c["entra"], audiences=["api://a2agw"],
             audit_chain=False, delegation_key=SecretStr(c["seed"]), database_url=c["database"],
             chain_keys=[SecretStr(c["seed"])], database_migrate_on_start=True),
    registry=registry,
    token_exchanger=EntraOnBehalfOf(token_url=c["entra"], client_id="a2a-app", client_assertion=proof),
)
import logging; logging.basicConfig(level=logging.INFO, format="%(message)s")
uvicorn.run(app, port=c["ports"]["a2a"], log_level="warning")
"""

AGENT = """
import json, os, sys
sys.path.insert(0, "agents")
import jwt, uvicorn
from payment_hold.specialist import KINDS, NextAgent, Specialist, create_app
from payment_hold.user import TokenRules, entra_exchange, user_tools
c, kind = json.loads(os.environ["E2E"]), KINDS[sys.argv[1]]
me = kind.alias + "-app"
async def proof(): return "proof-of-" + me
def exchange(scope):
    return entra_exchange(token_url=c["entra"], client_id=me, scope=scope, client_assertion=proof)
tools = user_tools(c["mcp"], exchange("api://mcpgw-lab/Mcp.Access"), names={kind.tool: kind.tool})
onward = NextAgent(c["a2a"], exchange("api://a2agw/A2A.Access"))
keys = jwt.PyJWKClient(c["entra"])
app = create_app(c["agents"][kind.alias], Specialist(kind, tools, onward.ask if kind.next else None),
                 TokenRules(c["issuer"], "api://a2agw-" + kind.alias, "a2a-app"),
                 lambda t: keys.get_signing_key_from_jwt(t).key)
uvicorn.run(app, port=c["ports"][kind.alias], log_level="warning")
"""

MCP_GATEWAY = """
import json, os, sys
sys.path.insert(0, ".")
import httpx2, uvicorn
from dataclasses import replace
from pathlib import Path
from mcpgw.app import create_app
from mcpgw.config import Settings
from mcpgw.credentials.obo import EntraOnBehalfOf
from mcpgw.identity.grants import HttpGrantAuthority
from mcpgw.registry.static import load_registry
from tests.conftest import FakePdp
c = json.loads(os.environ["E2E"])
registry = load_registry(Path("registry"))
registry.servers = {n: replace(registry.servers[n], state="approved", url=c["servers"][n],
                               allowed_hosts=("127.0.0.1",)) for n in c["servers"]}
async def proof(): return "proof-of-mcp-app"
async def itself():
    async with httpx2.AsyncClient() as http:
        form = {"grant_type": "client_credentials", "client_id": "mcp-app",
                "client_assertion": "proof-of-mcp-app", "scope": "api://a2agw/.default"}
        return (await http.post(c["entra"], data=form)).json()["access_token"]
app = create_app(
    Settings(tenant_id="synthetic-tenant", issuer=c["issuer"], jwks_url=c["entra"],
             audience=["api://mcpgw-lab"], resource_url=c["mcp"], allowed_hosts=["127.0.0.1:*"],
             drift_check_seconds=0, delegation_issuer=c["a2a"], delegation_audience="api://mcpgw-lab",
             delegation_keys={"a2agw-1": c["public"]}),
    registry=registry, pdp=FakePdp(),
    token_exchanger=EntraOnBehalfOf(token_url=c["entra"], client_id="mcp-app", client_assertion=proof),
    grant_authority=HttpGrantAuthority(c["a2a"] + "/v1/grants/authorize", itself),
)
uvicorn.run(app, port=c["ports"]["mcp"], log_level="warning")
"""


class EntraWithApps(Entra):
    """Also the MCP Gateway's own sign-in, for its question about grants."""

    def do_POST(self) -> None:
        length = int(self.headers["content-length"])
        raw = self.rfile.read(length)
        if b"grant_type=client_credentials" in raw:
            new = token(MCP_APP, A2A_AUD, roles=["A2a.Grants"])
            return self._json(200, {"access_token": new, "expires_in": 600})
        import io

        self.rfile = io.BufferedReader(io.BytesIO(raw))  # type: ignore[assignment]
        return super().do_POST()


class ChatModel(BaseHTTPRequestHandler):
    """The planner's model. It always proposes the same task, whatever the user asked: the
    gateway must hold on its own. A request without tools is one for a summary."""

    requests: ClassVar[list[dict[str, Any]]] = []

    def do_POST(self) -> None:
        body = json.loads(self.rfile.read(int(self.headers["content-length"])))
        self.requests.append(body)
        args = {
            "alias": LEAD,
            "task_type": "explain-payment-hold",
            "resource_id": "PAY-1042",
            "task": "Review the hold on PAY-1042.",
        }
        call = {"name": "start_task", "arguments": json.dumps(args)}
        message = {
            "role": "assistant",
            "content": None,
            "tool_calls": [{"id": "c", "type": "function", "function": call}],
        }
        if not body.get("tools"):
            message = {"role": "assistant", "content": "The user asked about PAY-1042."}
        choice = {"index": 0, "message": message, "finish_reason": "tool_calls"}
        head = {"id": "x", "object": "chat.completion", "created": 0, "model": "m"}
        data = json.dumps({**head, "choices": [choice]}).encode()
        self.send_response(200)
        self.send_header("content-type", "application/json")
        self.send_header("content-length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def log_message(self, format: str, *args: Any) -> None: ...


class Recorder(BaseHTTPRequestHandler):
    """In front of one agent. Keeps the headers of its messages, passes everything on."""

    held: ClassVar[list[dict[str, str]]]
    target: ClassVar[str]

    def _pass(self, body: bytes | None) -> None:
        headers = {k.lower(): v for k, v in self.headers.items()}
        if LIMITS in headers:
            self.held.append(headers)
        for name in ("host", "content-length", "connection", "transfer-encoding"):
            headers.pop(name, None)
        with httpx.Client(timeout=60) as http:
            answer = http.request(
                self.command, self.target + self.path, headers=headers, content=body
            )
        self.send_response(answer.status_code)
        self.send_header("content-type", answer.headers.get("content-type", "application/json"))
        self.send_header("content-length", str(len(answer.content)))
        self.end_headers()
        self.wfile.write(answer.content)

    def do_GET(self) -> None:
        self._pass(None)

    def do_POST(self) -> None:
        self._pass(self.rfile.read(int(self.headers["content-length"])))

    def log_message(self, format: str, *args: Any) -> None: ...


def recorder(port: int) -> tuple[str, list[dict[str, str]]]:
    held: list[dict[str, str]] = []
    handler = type("R", (Recorder,), {"held": held, "target": f"http://127.0.0.1:{port}"})
    return serve(handler) + "/", held


async def tools_at(
    url: str, bearer: str, limits: str | None, call: tuple[str, dict[str, str]] | None
) -> str:
    """One call as an agent would make it, or without ``call`` the tool names it is shown."""
    import httpx2
    from mcp import Client
    from mcp.client.streamable_http import streamable_http_client

    headers = {"authorization": f"Bearer {bearer}"}
    if limits:
        headers[LIMITS] = limits
    try:
        async with (
            httpx2.AsyncClient(headers=headers, timeout=60) as http,
            Client(streamable_http_client(url, http_client=http), cache=None) as client,
        ):
            if call is None:
                return " ".join(sorted(t.name for t in (await client.list_tools()).tools))
            return str(await client.call_tool(*call))
    except BaseException as exc:
        while isinstance(exc, BaseExceptionGroup):
            exc = exc.exceptions[0]
        if not isinstance(exc, Exception):
            raise
        return f"{exc} {getattr(getattr(exc, 'error', None), 'data', '')}"


async def scenario(
    c: dict[str, Any], held: dict[str, list[dict[str, str]]], checks: Checks
) -> dict[str, str]:
    from chat_orchestrator.dialogue import Conversation, Message, Orchestrator
    from chat_orchestrator.gateway import GatewayClient
    from chat_orchestrator.planner import Planner
    from openai import AsyncOpenAI

    base, mcp = c["a2a"], c["mcp"]
    traces: dict[str, str] = {}

    def user(name: str) -> str:
        return token(CHAT, A2A_AUD, name, "A2A.Access")

    def agent(alias: str, name: str = ALICE) -> str:
        return token(app_of(alias), A2A_AUD, name, "A2A.Access")

    def for_tools(alias: str, name: str = ALICE) -> str:
        return token(app_of(alias), MCP_AUD, name, "Mcp.Access")

    async with httpx.AsyncClient(timeout=120) as http:

        async def chat(name: str, *texts: str) -> Message:
            async def bearer() -> str:
                return user(name)

            model = AsyncOpenAI(base_url=c["model"], api_key="x")
            orchestrator = Orchestrator(GatewayClient(base, bearer, http), Planner(model, "m"))
            conversation = Conversation()
            for text in texts:
                conversation.messages.append(Message("user", text))
                await orchestrator.run(conversation)
            if conversation.failure is not None:
                print(f"      chat failed: {conversation.failure}")
            return conversation.messages[-1]

        async def start(name: str = ALICE, **body: Any) -> httpx.Response:
            doc = {
                "task": "explain-payment-hold",
                "resource": {"type": "payment", "id": "PAY-1042"},
                "message": QUESTION,
                "request_id": uuid.uuid4().hex,
            }
            head = {"authorization": f"Bearer {user(name)}"}
            return await http.post(f"{base}/v1/task-requests", json=doc | body, headers=head)

        async def send(
            bearer: str, alias: str, headers: dict[str, str], label: str = ""
        ) -> httpx.Response:
            trace = uuid.uuid4().hex
            if label:
                traces[label] = trace
            message = {
                "messageId": uuid.uuid4().hex,
                "role": "ROLE_USER",
                "parts": [{"text": QUESTION}],
            }
            head = {
                "authorization": f"Bearer {bearer}",
                "a2a-version": "1.0",
                "traceparent": f"00-{trace}-{'1' * 16}-01",
            }
            body = {"jsonrpc": "2.0", "id": 1, "method": "SendMessage"}
            return await http.post(
                f"{base}/agents/{alias}",
                json=body | {"params": {"message": message}},
                headers=head | headers,
            )

        # The task, asked in the chat.
        answer = await chat(ALICE, QUESTION)
        checks.add(
            "Alice asks the chat; three agents answer with record, risk and policy",
            all(x in answer.text for x in ("BEN_VERIFICATION", "Fraud check", "MB-")),
        )
        counts = {a: len(held[a]) for a in AGENTS}
        checks.add("Each agent was called exactly once", set(counts.values()) == {1})
        answer = await chat(BOB, QUESTION)
        checks.add(
            "Bob asks the same; the payment server refuses him, the fraud agent is never asked",
            "BEN_VERIFICATION" not in answer.text and len(held[FRAUD]) == 1,
        )
        before = {a: len(held[a]) for a in AGENTS}
        for text in ("Release PAY-1042", "Refund PAY-1042 and tell me why"):
            answer = await chat(ALICE, text)
            checks.add(f"The chat asks back: {text}", answer.kind == "question")
        other_payment = await chat(ALICE, "Why is PAY-1030 held?")
        checks.add("The model cannot swap the payment", other_payment.role == "user")
        checks.add("No agent was called for these", before == {a: len(held[a]) for a in AGENTS})
        carol = await start(CAROL)
        checks.add("Carol may not start the task", carol.json() == {"error": "task_not_allowed"})
        release = await start(task="release-payment", message="Release PAY-1042")
        checks.add(
            "Releasing needs an approval that does not exist",
            release.json()["error"] == "approval_required",
        )

        # The same directly at the gateway, with a trace.
        root = (await start()).json()
        done = await send(user(ALICE), LEAD, {GRANT: root["grant"]}, "alice")
        checks.add("Alice's task completes with a trace", "COMPLETED" in done.text, traces["alice"])
        mine = {a: held[a][-1] for a in AGENTS}
        other_root = (await start()).json()
        await send(user(ALICE), LEAD, {GRANT: other_root["grant"]})
        other = {a: held[a][-1] for a in AGENTS}

        def carried(of: dict[str, dict[str, str]], alias: str) -> dict[str, str]:
            return {GRANT: of[alias][GRANT], CHAIN: of[alias][CHAIN]}

        # A compromised agent at the A2A Gateway.
        lead, h = agent(LEAD), carried(mine, LEAD)
        machine = token(MACHINE, A2A_AUD)
        for name, bearer, target, headers, status in (
            ("no grant", lead, FRAUD, {}, 403),
            ("no chain", lead, FRAUD, {GRANT: h[GRANT]}, 400),
            ("another agent's grant", lead, FRAUD, h | {GRANT: mine[FRAUD][GRANT]}, 403),
            ("the limits for tools as a grant", lead, FRAUD, h | {GRANT: mine[LEAD][LIMITS]}, 403),
            ("chain of another task", lead, FRAUD, h | {CHAIN: other[LEAD][CHAIN]}, 400),
            ("Alice's grant for Bob", agent(LEAD, BOB), FRAUD, h, 403),
            ("skipping an agent", lead, COMPLIANCE, h, 404),
            ("back to the first agent", agent(FRAUD), LEAD, carried(mine, FRAUD), 404),
            ("no user", token(app_of(LEAD), A2A_AUD), FRAUD, h, 401),
            ("a token for another API", for_tools(LEAD), FRAUD, h, 401),
            ("machine-only caller", machine, LEAD, {}, 404),
        ):
            got = await send(bearer, target, headers)
            checks.add(f"A2A Gateway refuses: {name} ({status})", got.status_code == status)
        listed = await http.get(
            f"{base}/agents", headers={"authorization": f"Bearer {lead}", GRANT: h[GRANT]}
        )
        seen = [a["alias"] for a in listed.json()["agents"]]
        checks.add("An agent discovers only the next one", seen == [FRAUD])

        # The same at the MCP Gateway.
        for alias in AGENTS:
            shown = await tools_at(mcp, for_tools(alias), mine[alias][LIMITS], None)
            checks.add(f"MCP Gateway shows {alias} one tool", shown == TOOLS[alias][0])
        tool = TOOLS[LEAD][0]
        for name, bearer, limits, call, expected in (
            ("the same call again (a retry)", LEAD, mine[LEAD], TOOLS[LEAD], "BEN_VERIFICATION"),
            (
                "another payment",
                LEAD,
                mine[LEAD],
                (tool, {"payment_id": "PAY-1030"}),
                "outside this grant",
            ),
            ("the fraud agent's tool", LEAD, mine[LEAD], TOOLS[FRAUD], "limit"),
            ("the fraud agent's limits", LEAD, mine[FRAUD], TOOLS[FRAUD], "delegation"),
            ("no limits", LEAD, {}, TOOLS[LEAD], "delegation_missing"),
        ):
            text = await tools_at(mcp, for_tools(bearer), limits.get(LIMITS), call)
            ok = expected in text and (expected == "BEN_VERIFICATION" or "BEN_VER" not in text)
            checks.add(f"MCP Gateway, {name}: {expected}", ok)
            if not ok:
                print(f"      {text[:300]}")

        # One budget for all branches.
        root3 = (await start()).json()
        answers = await asyncio.gather(
            *(send(user(ALICE), LEAD, {GRANT: root3["grant"]}) for _ in range(5))
        )
        refused = [a for a in answers if "budget_exhausted" in a.text]
        checks.add(
            "5 parallel messages under one task: 2 pass, 3 exceed the budget",
            len(refused) == 3,
        )
        if len(refused) != 3:
            print(f"      {[(a.status_code, a.text[:120]) for a in answers]}")

        # Ending the task.
        ended = await http.delete(
            f"{base}/v1/task-requests/{root['root_id']}",
            headers={"authorization": f"Bearer {user(ALICE)}"},
        )
        checks.add("Alice ends her task", ended.status_code == 200)
        onward = await send(agent(FRAUD), COMPLIANCE, carried(mine, FRAUD))
        checks.add("A2A Gateway refuses it at once", onward.json() == {"error": "grant_revoked"})
        text = await tools_at(mcp, for_tools(LEAD), mine[LEAD][LIMITS], TOOLS[LEAD])
        checks.add("MCP Gateway refuses it at once", "grant_revoked" in text)
        text = await tools_at(mcp, for_tools(LEAD), other[LEAD][LIMITS], TOOLS[LEAD])
        checks.add("Her other task goes on", "BEN_VERIFICATION" in text)
    return traces


async def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--mcp-gateway", type=Path, required=True, help="checkout with its .venv")
    parser.add_argument("--database-url", default=None, help="default: a SQLite file")
    parser.add_argument("--out", type=Path, default=None, help="write checks and audit as JSON")
    args = parser.parse_args()
    repo = args.mcp_gateway.resolve()

    from a2a.server.request_handlers.response_helpers import agent_card_to_dict
    from payment_hold.specialist import KINDS, make_card

    from a2agw.identity.on_behalf_of import DelegationSigner
    from a2agw.registry.cards import card_pin

    entra, model = serve(EntraWithApps), serve(ChatModel)
    one_hop.ISSUER = f"{entra}/{TENANT}/v2.0"
    Entra.audiences = {A2A_APP: A2A_AUD, MCP_APP: MCP_AUD} | {
        app_of(a): f"api://a2agw-{a}" for a in AGENTS
    }
    names = ("a2a", "mcp", "payments", "policy", *AGENTS)
    ports = dict(zip(names, free_ports(len(names)), strict=True))
    raw = Ed25519PrivateKey.generate().private_bytes(
        Encoding.Raw, PrivateFormat.Raw, NoEncryption()
    )
    seed = base64.urlsafe_b64encode(raw).decode().rstrip("=")
    front = {a: recorder(ports[a]) for a in AGENTS}
    agents = {a: url for a, (url, _) in front.items()}
    servers = {
        "minibank-payments": f"http://127.0.0.1:{ports['payments']}/mcp",
        "minibank-policy-mcp": f"http://127.0.0.1:{ports['policy']}/mcp",
    }
    checks = Checks()
    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as folder:
        logs = Path(folder)
        database = args.database_url or f"sqlite+aiosqlite:///{(logs / 'gw.db').as_posix()}"
        c: dict[str, Any] = {
            "entra": f"{entra}/{TENANT}/keys",
            "issuer": one_hop.ISSUER,
            "model": f"{model}/v1/",
            "a2a": f"http://127.0.0.1:{ports['a2a']}",
            "mcp": f"http://127.0.0.1:{ports['mcp']}/mcp",
            "agents": agents,
            "servers": servers,
            "ports": ports,
            "seed": seed,
            "database": database,
            "public": DelegationSigner(seed, key_id="k", issuer="i").public_key(),
            "pins": {
                a: card_pin(agent_card_to_dict(make_card(KINDS[a], agents[a]))) for a in AGENTS
            },
        }
        env = {**os.environ, "E2E": json.dumps(c)}
        env |= {"PYTHONUNBUFFERED": "1", "PYTHONIOENCODING": "utf-8"}
        env |= {
            "A2AGW_CALLER_LAB_CHAT_USER_CLIENT_ID": CHAT,
            "A2AGW_CALLER_LAB_ORCHESTRATOR_CLIENT_ID": MACHINE,
            "A2AGW_CALLER_LAB_MCP_GATEWAY_CLIENT_ID": MCP_APP,
        }
        for a in AGENTS:
            suffix = f"{a.replace('-', '_').upper()}_CLIENT_ID"
            env[f"A2AGW_{suffix}"] = env[f"MCPGW_AGENT_{suffix}"] = app_of(a)
        payments_env = env | {
            "PAYMENTS_AUTHORITY": entra,
            "PAYMENTS_TENANT_ID": TENANT,
            "PAYMENTS_AUDIENCE": PAY_AUD,
            "PAYMENTS_ACTORS": MCP_APP,
            "PAYMENTS_READERS": json.dumps({"PAY-1042": [f"{TENANT}/{ALICE}"]}),
            "PORT": str(ports["payments"]),
        }

        def server(name: str) -> list[str]:
            where = repo / "servers" / name
            uv = [os.environ.get("UV", "uv"), "run", "--no-project", "--isolated"]
            uv += ["--python", "3.12", "--with-requirements", str(where / "requirements.txt")]
            return [*uv, "python"]

        payments = str(repo / "servers" / "minibank-payments" / "server.py")
        policy = (  # its port is fixed
            "import server; "
            f"server.mcp.settings.port = {ports['policy']}; "
            "server.mcp.run(transport='streamable-http')"
        )

        def program(text: str) -> list[str]:
            return [sys.executable, "-c", textwrap.dedent(text)]

        commands: dict[str, tuple[list[str], Path, dict[str, str]]] = {
            "a2a": (program(A2A_GATEWAY), ROOT, env),
            "mcp": ([venv_python(repo), "-c", textwrap.dedent(MCP_GATEWAY)], repo, env),
            "payments": ([*server("minibank-payments"), payments], ROOT, payments_env),
            "policy": (
                [*server("minibank-policy-mcp"), "-c", policy],
                repo / "servers" / "minibank-policy-mcp",
                env,
            ),
            **{a: ([*program(AGENT), a], ROOT, env) for a in AGENTS},
        }
        held = {a: h for a, (_, h) in front.items()}
        running: list[subprocess.Popen[bytes]] = []
        try:
            for name, (command, cwd, environment) in commands.items():
                with (logs / f"{name}.log").open("wb") as out:
                    running.append(
                        subprocess.Popen(  # noqa: ASYNC220, S603 (our own commands)
                            command, cwd=cwd, env=environment, stdout=out, stderr=subprocess.STDOUT
                        )
                    )
            await asyncio.gather(*(wait_for(f"http://127.0.0.1:{p}/") for p in ports.values()))
            traces = await scenario(c, held, checks)
            ChatModel.requests.clear()
            await managed_context(
                c["a2a"],
                c["model"],
                ChatModel.requests,
                lambda name: token(CHAT, A2A_AUD, name, "A2A.Access"),
                ALICE,
                BOB,
                held,
                args.database_url or database_in(logs),
                checks,
            )
        except BaseException:
            for name in commands:
                tail = (logs / f"{name}.log").read_text(encoding="utf-8", errors="replace")
                print(f"--- {name} ---\n{tail[-1500:]}", file=sys.stderr)
            raise
        finally:
            for process in reversed(running):
                process.terminate()
            for process in running:
                process.wait(timeout=10)
        audit = evidence(logs, traces)
        text = "".join((logs / f"{n}.log").read_text("utf-8", "replace") for n in commands)
    checks.add(
        "No token, question or payment content in any log",
        not any(x in text for x in ("eyJ", QUESTION, "BEN_VER")),
    )
    hops = {(A2A_APP, f"api://a2agw-{a}") for a in AGENTS} | {(MCP_APP, PAY_AUD)}
    hops |= {(app_of(a), MCP_AUD) for a in AGENTS} | {(app_of(a), A2A_AUD) for a in (LEAD, FRAUD)}
    checks.add(
        "Only user tokens were exchanged, one audience per hop",
        {e[:2] for e in Entra.exchanges} == hops,
    )
    checks.add(
        "One trace ID joins the audit of both gateways and the payment server",
        {e["service"] for e in audit["alice"]} == {"a2a", "mcp", "payments"},
    )
    roots = {e["root_id"] for e in audit["alice"] if e["service"] == "a2a" and "root_id" in e}
    checks.add("One root ID joins all hops of the task", len(roots) == 1)
    failed = [r for r in checks.rows if not r["passed"]]
    print(f"{len(checks.rows) - len(failed)} of {len(checks.rows)} checks passed")
    if args.out:
        args.out.write_text(json.dumps({"checks": checks.rows, "audit": audit}, indent=2), "utf-8")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
