"""End-to-end proof of the Model Gateway between agents and models (ADR 0018 to 0020).

    chat -> Model Gateway (which agent?) -> A2A Gateway -> payment-hold agent
                payment-hold agent -> Model Gateway and MCP Gateway -> payment and policy servers

Real parts, each in its own process over HTTP: Model Gateway with a database, A2A Gateway with a
database, payment-hold agent, MCP Gateway, the payment server and the policy server; the chat's
orchestrator runs in this process. Stand-ins: Entra, the models (they count who asked them), the
shared budget ledger, which does not exist yet, and MCP Gateway's policy engine (the test double
of its Rego baseline). Nothing leaves localhost; no Azure is used and nothing is paid.

    uv run python scripts/e2e_model_gateway.py --mcp-gateway ../mcp-gateway [--out trace.json]
"""

from __future__ import annotations

import argparse
import asyncio
import base64
import copy
import json
import os
import re
import subprocess
import sys
import tempfile
import textwrap
import time
import uuid
from http.server import BaseHTTPRequestHandler
from pathlib import Path
from typing import Any, ClassVar

import e2e_user_identity as one_hop
import httpx
import yaml
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from cryptography.hazmat.primitives.serialization import Encoding, NoEncryption, PrivateFormat
from e2e_user_identity import (
    A2A_APP,
    A2A_AUD,
    AGENT_APP,
    AGENT_AUD,
    ALICE,
    BOB,
    CAROL,
    CHAT,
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

from modelgw.registry.manifests import read_documents

sys.path.insert(0, str(ROOT / "agents"))
MODEL_AUD, MODEL_APP = "api://modelgw", "modelgw-app"
SMALL, LARGE, STALE = "fixture-small", "fixture-large", "stale-price"
QUESTION = "Why is PAY-1042 on hold?"
GRANT = "a2a-gateway-grant"
BUDGET = 600  # micro-USD per task, two calls of at most 240

# --- The programs; settings arrive as JSON in E2E -------------------------------------------------

MODEL_GATEWAY = """
import asyncio, json, os, sys
sys.path.insert(0, ".")
import httpx, uvicorn
from sqlalchemy.ext.asyncio import create_async_engine
from modelgw.app import create_app
from modelgw.config import Settings
from modelgw.grants import A2AGateway
from modelgw.providers.azure_openai import AzureOpenAI
from tests.model_ledger import TestLedger
c = json.loads(os.environ["E2E"])
ledger = TestLedger(create_async_engine(c["ledger"]))
asyncio.run(ledger.open(task=c["budget"]))
http = httpx.AsyncClient(trust_env=False, timeout=30)
async def itself():
    form = {"grant_type": "client_credentials", "client_id": "modelgw-app",
            "client_assertion": "proof-of-modelgw-app", "scope": "api://a2agw/.default"}
    return (await http.post(c["entra"], data=form)).json()["access_token"]
async def provider(): return "provider-token"
app = create_app(
    Settings(registry_refresh_seconds=0.2),
    adapters={"azure-openai": AzureOpenAI(http, provider)},
    grant_check=A2AGateway(http, c["a2a"], itself), ledger=ledger,
)
import logging; logging.basicConfig(level=logging.INFO, format="%(message)s")
logging.getLogger("httpx").setLevel(logging.WARNING)
uvicorn.run(app, port=c["ports"]["modelgw"], log_level="warning")
"""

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
agent = replace(registry.agents["payment-hold-user"], state="approved", endpoint=c["agent"],
                card_url=c["agent"] + ".well-known/agent-card.json", card_sha256=c["pin"])
registry = replace(registry, agents={**registry.agents, "payment-hold-user": agent})
async def proof(): return "proof-of-a2a-app"
app = create_app(
    Settings(public_url=c["a2a"], issuer=c["issuer"], jwks_url=c["entra"], audiences=["api://a2agw"],
             audit_chain=False, delegation_key=SecretStr(c["seed"]), database_url=c["a2a_database"],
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
from openai import AsyncOpenAI
from payment_hold.analyst import Analyst
from payment_hold.server import create_user_app
from payment_hold.user import TokenRules, entra_exchange, user_model_token, user_tools
c = json.loads(os.environ["E2E"])
async def proof(): return "proof-of-agent-app"
def exchange(scope):
    return entra_exchange(token_url=c["entra"], client_id="agent-app", scope=scope,
                          client_assertion=proof)
keys = jwt.PyJWKClient(c["entra"])
model = AsyncOpenAI(base_url=c["modelgw"] + "/v1", max_retries=0,
                    api_key=user_model_token(exchange("api://modelgw/Models.Access")))
app = create_user_app(
    c["agent"],
    Analyst(model, "analysis", user_tools(c["mcp"], exchange("api://mcpgw-lab/Mcp.Access")),
            gateway=True),
    TokenRules(c["issuer"], "api://a2agw-payment-hold-user", "a2a-app"),
    lambda t: keys.get_signing_key_from_jwt(t).key,
)
uvicorn.run(app, port=c["ports"]["agent"], log_level="warning")
"""

MCP_GATEWAY = """
import json, os, sys
sys.path.insert(0, ".")
import uvicorn
from dataclasses import replace
from pathlib import Path
from mcpgw.app import create_app
from mcpgw.config import Settings
from mcpgw.credentials.obo import EntraOnBehalfOf
from mcpgw.registry.static import load_registry
from tests.conftest import FakePdp
c = json.loads(os.environ["E2E"])
registry = load_registry(Path("registry"))
registry.servers = {n: replace(registry.servers[n], state="approved", url=u,
                               allowed_hosts=("127.0.0.1",)) for n, u in c["servers"].items()}
async def proof(): return "proof-of-mcp-app"
app = create_app(
    Settings(tenant_id="synthetic-tenant", issuer=c["issuer"], jwks_url=c["entra"],
             audience=["api://mcpgw-lab"], resource_url=c["mcp"], allowed_hosts=["127.0.0.1:*"],
             drift_check_seconds=0, delegation_issuer=c["a2a"], delegation_audience="api://mcpgw-lab",
             delegation_keys={"a2agw-1": c["public"]}),
    registry=registry, pdp=FakePdp(),
    token_exchanger=EntraOnBehalfOf(token_url=c["entra"], client_id="mcp-app", client_assertion=proof),
)
uvicorn.run(app, port=c["ports"]["mcp"], log_level="warning")
"""


class EntraWithApps(Entra):
    """Also the Model Gateway's own sign-in, for its question about grants."""

    def do_POST(self) -> None:
        import io

        raw = self.rfile.read(int(self.headers["content-length"]))
        if b"grant_type=client_credentials" in raw:
            new = token(MODEL_APP, A2A_AUD, roles=["A2a.GrantStatus"])
            return self._json(200, {"access_token": new, "expires_in": 600})
        self.rfile = io.BufferedReader(io.BytesIO(raw))  # type: ignore[assignment]
        return super().do_POST()


class Models(BaseHTTPRequestHandler):
    """Both models. ``asked`` proves who was called and with what; ``mode`` breaks one of them."""

    asked: ClassVar[list[dict[str, Any]]] = []
    tokens: ClassVar[set[str]] = set()
    mode: ClassVar[dict[str, str]] = {}

    def do_POST(self) -> None:
        body = json.loads(self.rfile.read(int(self.headers["content-length"])))
        self.asked.append(body)
        self.tokens.add(self.headers["authorization"])
        name = body["model"]
        mode = self.mode.get(name, "")
        if mode == "429":
            return self._send(b"{}", 429, **{"retry-after": "1"})
        if mode == "slow":
            time.sleep(3)
        message = self._message(body, mode)
        head = {"id": "x", "model": f"{name}-1"}
        if body.get("stream"):
            return self._stream(head, cut=mode == "cut")
        choice = {"index": 0, "message": message, "finish_reason": "stop"}
        if message.get("tool_calls"):
            choice["finish_reason"] = "tool_calls"
        usage = {"prompt_tokens": 100, "completion_tokens": 10}
        self._send(json.dumps(head | {"choices": [choice], "usage": usage}).encode())

    def _message(self, body: dict[str, Any], mode: str) -> dict[str, Any]:
        names = {t["function"]["name"] for t in body.get("tools", [])}
        told = [json.loads(m["content"]) for m in body["messages"] if m["role"] == "tool"]
        asked = " ".join(str(m["content"]) for m in body["messages"] if m["role"] == "user")
        if "delegate" in names:
            args = {"alias": "payment-hold-user", "task": "Why is PAY-1042 on hold?"}
            call = ("delegate", {"text": "x"} if mode == "malformed" else args)
        elif "get_payment" in names and not told:
            call = ("get_payment", {"payment_id": re.findall(r"PAY-\d{4}", asked)[0]})
        elif "get_payment" in names and len(told) == 1 and told[0].get("status") == "held":
            call = ("get_hold_policy", {"reason_code": told[0]["reason"]})
        else:
            policy = told[-1].get("policyId", "none") if told else "none"
            return {"role": "assistant", "content": f"It is held, policy {policy}."}
        function = {"name": call[0], "arguments": json.dumps(call[1])}
        calls = [{"id": "c1", "type": "function", "function": function}]
        return {"role": "assistant", "content": None, "tool_calls": calls}

    def _stream(self, head: dict[str, Any], cut: bool) -> None:
        def piece(delta: dict[str, Any], finish: str | None = None) -> dict[str, Any]:
            return head | {"choices": [{"index": 0, "delta": delta, "finish_reason": finish}]}

        pieces = [piece({"role": "assistant", "content": ""}), piece({"content": "It is "})]
        if not cut:
            usage = {"prompt_tokens": 100, "completion_tokens": 10}
            pieces += [piece({"content": "held."}), piece({}, "stop")]
            pieces += [head | {"choices": [], "usage": usage}]
        text = "".join(f"data: {json.dumps(p)}\n\n" for p in pieces)
        self._send((text + ("" if cut else "data: [DONE]\n\n")).encode(), kind="text/event-stream")

    def _send(
        self, data: bytes, status: int = 200, kind: str = "application/json", **more: str
    ) -> None:
        try:
            self.send_response(status)
            for k, v in {"content-type": kind, "content-length": str(len(data)), **more}.items():
                self.send_header(k, v)
            self.end_headers()
            self.wfile.write(data)
        except OSError:
            pass  # the gateway did not wait

    def log_message(self, format: str, *args: Any) -> None: ...


def model_registry(root: Path) -> Path:
    """The sample registry with the callers and profiles of this proof."""
    docs = copy.deepcopy(read_documents(ROOT / "model-registry"))
    items: Any = docs.items
    purposes = ["agent-selection", "chat-summary", "payment-analysis"]
    for name in (SMALL, LARGE):
        items["deployments"][name]["purposes"] = purposes
    items["prices"][STALE] = items["prices"][SMALL] | {
        "id": STALE,
        "checked_on": "2025-01-01",
        "valid_until": "2025-12-31",
    }
    items["deployments"][STALE] = items["deployments"][SMALL] | {"id": STALE, "price": STALE}
    caller = items["callers"]["demo-agent"] | {
        "on_behalf_of": True,
        "limits": {"requests_per_minute": 1000, "concurrent": 50},
    }
    items["callers"] = {
        "lab-chat-user": caller
        | {
            "id": "lab-chat-user",
            "client_id_env": "E2E_CHAT",
            "holder": "lab-chat-user",
            "purposes": ["agent-selection", "chat-summary"],
        },
        "lab-payment-hold-user": caller
        | {
            "id": "lab-payment-hold-user",
            "client_id_env": "E2E_AGENT",
            "data_class": "confidential",
            "purposes": ["payment-analysis"],
        },
    }
    base = items["profiles"]["standard"]
    chat, agent, two = ["lab-chat-user"], ["lab-payment-hold-user"], [SMALL, LARGE]

    def profile(name: str, callers: list[str], **changes: Any) -> dict[str, Any]:
        limits = base["limits"] | changes.pop("limits", {})
        return base | {"id": name, "callers": callers, **changes, "limits": limits}

    items["profiles"] = {
        p["id"]: p
        for p in (
            profile("chat", chat, mode="cascade", candidates=two, limits={"max_attempts": 2}),
            profile("analysis", agent, candidates=two, limits={"max_attempts": 2}),
            profile("quick", chat, limits={"deadline_seconds": 1}),
            profile("only-small", chat),
            profile("strict", chat, budget="required", limits={"max_output_tokens": 500}),
            profile("stale", chat, budget="required", candidates=[STALE]),
        )
    }
    for kind, group in items.items():
        (root / kind).mkdir(parents=True)
        for name, doc in group.items():
            (root / kind / f"{name}.yaml").write_text(yaml.safe_dump(doc), encoding="utf-8")
    (root / "policy.yaml").write_text(yaml.safe_dump(docs.policy), encoding="utf-8")
    return root


async def scenario(c: dict[str, Any], operate: Any, checks: Checks) -> dict[str, str]:
    from chat_orchestrator.dialogue import Conversation, Message, Orchestrator
    from chat_orchestrator.gateway import GatewayClient
    from chat_orchestrator.planner import Planner
    from openai import AsyncOpenAI

    base, models = c["a2a"], c["modelgw"]
    traces: dict[str, str] = {}

    def user(name: str) -> str:
        return token(CHAT, A2A_AUD, name, "A2A.Access")

    def for_model(name: str = ALICE, app: str = CHAT, **kw: Any) -> str:
        return token(app, MODEL_AUD, name, "Models.Access", **kw)

    async with httpx.AsyncClient(timeout=60) as http:

        async def chat(name: str) -> Message:
            async def bearer() -> str:
                return user(name)

            client = AsyncOpenAI(base_url=f"{models}/v1", api_key=for_model(name), max_retries=0)
            planner = Planner(client, "chat", gateway=True)
            talk = Conversation()
            talk.messages.append(Message("user", QUESTION))
            await Orchestrator(GatewayClient(base, bearer, http), planner).run(talk)
            if talk.failure is not None:
                print(f"      chat failed: {talk.failure}")
            return talk.messages[-1]

        async def ask(
            bearer: str | None = None,
            headers: dict[str, str] | None = None,
            text: str = "Hello",
            **fields: Any,
        ) -> httpx.Response:
            body = {
                "model": "only-small",
                "messages": [{"role": "user", "content": text}],
                "max_completion_tokens": 500,
                "gateway": {"version": 1, "purpose": "agent-selection"},
            }
            head = {"authorization": f"Bearer {bearer or for_model()}"}
            head["idempotency-key"] = uuid.uuid4().hex
            return await http.post(
                f"{models}/v1/chat/completions", json=body | fields, headers=head | (headers or {})
            )

        def code(answer: httpx.Response) -> str:
            error = answer.json().get("error", {})
            return str(error.get("code", "")) if isinstance(error, dict) else str(error)

        async def refused(name: str, expected: str, answer: Any, dispatched: int = 0) -> None:
            before = len(Models.asked)
            got = await answer
            ok = code(got) == expected and len(Models.asked) - before == dispatched
            checks.add(f"{name}: {expected}, {dispatched} calls to a model", ok)
            if not ok:
                print(f"      {got.status_code} {got.text[:300]} {len(Models.asked) - before}")

        # The A2A Gateway shows an agent once it has read its card.
        for _ in range(60):
            head = {"authorization": f"Bearer {user(ALICE)}"}
            listed = (await http.get(f"{base}/agents", headers=head)).json()["agents"]
            if "payment-hold-user" in {a["alias"] for a in listed}:
                break
            await asyncio.sleep(0.5)

        # PAY-1042, asked in the chat.
        answer = await chat(ALICE)
        checks.add(
            "Alice asks the chat; model, agent, records and policy answer through all gateways",
            "MB-BEN" in answer.text,
        )
        if "MB-BEN" not in answer.text:
            print(f"      {answer.text[:300]}")
        checks.add("It took four calls to a model", len(Models.asked) == 4)
        Models.asked.clear()
        answer = await chat(BOB)
        checks.add(
            "Bob asks the same; the payment server refuses him, no model sees the record",
            "MB-BEN" not in answer.text and "BEN_VER" not in json.dumps(Models.asked),
        )
        Models.asked.clear()
        answer = await chat(CAROL)
        checks.add(
            "Carol may use the chat's model, but she reaches no agent",
            "MB-BEN" not in answer.text
            and not any("get_payment" in json.dumps(b.get("tools")) for b in Models.asked),
        )
        before = len(Models.asked)
        both = await asyncio.gather(*(chat(u) for u in [ALICE, BOB] * 3))
        checks.add(
            "6 chats at once never mix the two users",
            ["MB-BEN" in m.text for m in both] == [True, False] * 3 and len(Models.asked) > before,
        )

        # The same with a trace, straight at the A2A Gateway.
        traces["alice"] = uuid.uuid4().hex
        message = {
            "messageId": uuid.uuid4().hex,
            "role": "ROLE_USER",
            "parts": [{"text": QUESTION}],
        }
        done = await http.post(
            f"{base}/agents/payment-hold-user",
            json={
                "jsonrpc": "2.0",
                "id": 1,
                "method": "SendMessage",
                "params": {"message": message},
            },
            headers={
                "authorization": f"Bearer {user(ALICE)}",
                "a2a-version": "1.0",
                "traceparent": f"00-{traces['alice']}-{'1' * 16}-01",
            },
        )
        checks.add("Alice's task completes with a trace", "MB-BEN" in done.text, traces["alice"])

        # Who may ask.
        expired = int(time.time()) - 600
        for name, bearer in (
            ("the chat without a user", token(CHAT, MODEL_AUD)),
            ("a token for another API", user(ALICE)),
            ("an unregistered application", for_model(app="evil")),
            ("an expired token", for_model(exp=expired)),
        ):
            await refused(f"Refused: {name}", "unauthorized", ask(bearer))
        await refused("The agent's profile for the chat", "unknown_profile", ask(model="analysis"))
        purpose = {"version": 1, "purpose": "payment-analysis"}
        await refused("Another agent's purpose", "invalid_request", ask(gateway=purpose))

        # What the registry says, and the kill switch.
        await refused(
            "A stale price where money counts", "no_eligible_deployment", ask(model="stale")
        )
        await refused("A request that is too long", "context_overflow", ask(text="word " * 8_000))
        await operate("suspend", "deployment", SMALL, "--reason", "e2e")
        await asyncio.sleep(1)
        await refused("A disabled model", "no_eligible_deployment", ask())
        Models.asked.clear()
        answer = await chat(ALICE)
        checks.add(
            "The chat goes on with the other approved model",
            "MB-BEN" in answer.text and {b["model"] for b in Models.asked} == {LARGE},
        )
        await operate("reinstate", "1")
        await asyncio.sleep(1)

        # Failures of a provider.
        Models.mode = {SMALL: "malformed"}
        Models.asked.clear()
        answer = await chat(ALICE)
        checks.add(
            "A malformed choice is repaired by one step up, before any agent is called",
            "MB-BEN" in answer.text and [b["model"] for b in Models.asked][:2] == [SMALL, LARGE],
        )
        Models.mode = {SMALL: "429"}
        Models.asked.clear()
        answer = await chat(ALICE)
        checks.add(
            "A throttled model is replaced by the other one",
            "MB-BEN" in answer.text and LARGE in {b["model"] for b in Models.asked},
        )
        await asyncio.sleep(1.5)  # as long as the provider asked for
        Models.mode = {SMALL: "slow"}
        await refused("A model that does not answer", "deadline_exceeded", ask(model="quick"), 1)
        Models.mode = {SMALL: "cut"}
        before = len(Models.asked)
        cut = await ask(stream=True)
        checks.add(
            "A cut stream ends with an error, is not repeated and is not called complete",
            '"error"' in cut.text and "[DONE]" not in cut.text and len(Models.asked) == before + 1,
        )
        Models.mode = {}
        await refused(
            "After three failures in a row it is left alone", "provider_unavailable", ask()
        )
        await asyncio.sleep(2)
        whole = await ask(stream=True)
        checks.add("A whole stream is complete", whole.text.rstrip().endswith("[DONE]"))

        # Once is once.
        key = {"idempotency-key": uuid.uuid4().hex}
        checks.add(
            "A request with a new key is answered", (await ask(headers=key)).status_code == 200
        )
        await refused("The same request again", "already_dispatched", ask(headers=key))

        # A task: its grant, its money, its end.
        async def start() -> dict[str, Any]:
            doc = {
                "task": "explain-payment-hold",
                "resource": {"type": "payment", "id": "PAY-1042"},
                "message": QUESTION,
                "request_id": uuid.uuid4().hex,
            }
            head = {"authorization": f"Bearer {user(ALICE)}"}
            return (await http.post(f"{base}/v1/task-requests", json=doc, headers=head)).json()

        task = await start()
        grant = {GRANT: task["grant"]}
        checks.add("A call within a task", (await ask(headers=grant)).status_code == 200)
        await refused("Alice's grant for Bob", "grant_refused", ask(for_model(BOB), grant))
        await refused("A made-up grant", "grant_refused", ask(headers={GRANT: "made-up"}))
        before = len(Models.asked)
        many = await asyncio.gather(*(ask(headers=grant, model="strict") for _ in range(6)))
        ok = [a for a in many if a.status_code == 200]
        out = [a for a in many if a.status_code != 200]
        checks.add(
            "6 calls at once on the last money of a task: some pass, the rest never reach a model",
            0 < len(ok) < 6
            and {code(a) for a in out} == {"budget_exceeded"}
            and len(Models.asked) == before + len(ok),
        )
        if len(ok) in (0, 6):
            print(f"      {[(a.status_code, a.text[:200]) for a in many][:2]}")
        head = {"authorization": f"Bearer {user(ALICE)}"}
        await http.delete(f"{base}/v1/task-requests/{task['root_id']}", headers=head)
        await refused("After Alice ends the task", "grant_refused", ask(headers=grant))
        checks.add("Without the task she goes on", (await ask()).status_code == 200)
    return traces


async def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--mcp-gateway", type=Path, required=True, help="checkout with its .venv")
    parser.add_argument("--out", type=Path, default=None, help="write checks and audit as JSON")
    args = parser.parse_args()
    repo = args.mcp_gateway.resolve()

    from a2a.server.request_handlers.response_helpers import agent_card_to_dict
    from payment_hold.server import make_card

    from a2agw.identity.on_behalf_of import DelegationSigner
    from a2agw.registry.cards import card_pin

    entra, model = serve(EntraWithApps), serve(Models)
    one_hop.ISSUER = f"{entra}/{TENANT}/v2.0"
    names = ("a2a", "mcp", "modelgw", "agent", "payments", "policy")
    ports = dict(zip(names, free_ports(len(names)), strict=True))
    at = {n: f"http://127.0.0.1:{p}" for n, p in ports.items()}
    raw = Ed25519PrivateKey.generate().private_bytes(
        Encoding.Raw, PrivateFormat.Raw, NoEncryption()
    )
    seed = base64.urlsafe_b64encode(raw).decode().rstrip("=")
    checks = Checks()
    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as folder:
        logs = Path(folder)

        def database(name: str) -> str:
            return f"sqlite+aiosqlite:///{(logs / name).as_posix()}"

        c: dict[str, Any] = {
            "entra": f"{entra}/{TENANT}/keys",
            "issuer": one_hop.ISSUER,
            "a2a": at["a2a"],
            "modelgw": at["modelgw"],
            "agent": at["agent"] + "/",
            "mcp": at["mcp"] + "/mcp",
            "servers": {
                "minibank-payments": at["payments"] + "/mcp",
                "minibank-policy-mcp": at["policy"] + "/mcp",
            },
            "ports": ports,
            "seed": seed,
            "public": DelegationSigner(seed, key_id="k", issuer="i").public_key(),
            "a2a_database": database("a2a.db"),
            "ledger": database("ledger.db"),
            "budget": BUDGET,
            "pin": card_pin(agent_card_to_dict(make_card(at["agent"] + "/"))),
        }
        env = {**os.environ, "E2E": json.dumps(c)}
        env |= {
            "PYTHONUNBUFFERED": "1",
            "PYTHONIOENCODING": "utf-8",
            "A2AGW_CALLER_LAB_CHAT_USER_CLIENT_ID": CHAT,
            "A2AGW_CALLER_LAB_MODEL_GATEWAY_CLIENT_ID": MODEL_APP,
            "A2AGW_PAYMENT_HOLD_USER_CLIENT_ID": AGENT_APP,
            "MCPGW_AGENT_PAYMENT_HOLD_USER_CLIENT_ID": AGENT_APP,
        }
        modelgw_env = env | {
            "E2E_CHAT": CHAT,
            "E2E_AGENT": AGENT_APP,
            "MODELGW_REGISTRY_DIR": str(model_registry(logs / "model-registry")),
            "MODELGW_ALLOW_FIXTURES": "true",
            "MODELGW_CIRCUIT_SECONDS": "2",
            "MODELGW_ISSUER": one_hop.ISSUER,
            "MODELGW_JWKS_URL": c["entra"],
            "MODELGW_AUDIENCES": json.dumps([MODEL_AUD]),
            "MODELGW_ENDPOINTS": json.dumps(
                {"local-azure-openai": model, "local-bedrock": "https://b.invalid"}
            ),
            "MODELGW_DATABASE_URL": database("modelgw.db"),
            "MODELGW_DATABASE_MIGRATE_ON_START": "true",
        }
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
            "modelgw": (program(MODEL_GATEWAY), ROOT, modelgw_env),
            "agent": (program(AGENT), ROOT, env),
            "mcp": ([venv_python(repo), "-c", textwrap.dedent(MCP_GATEWAY)], repo, env),
            "payments": ([*server("minibank-payments"), payments], ROOT, payments_env),
            "policy": (
                [*server("minibank-policy-mcp"), "-c", policy],
                repo / "servers" / "minibank-policy-mcp",
                env,
            ),
        }

        async def operate(*words: str) -> None:
            """The command line of an operator, against the same database."""
            run = [sys.executable, "-c", "from modelgw.cli import main; raise SystemExit(main())"]
            process = await asyncio.create_subprocess_exec(
                *run, *words, cwd=ROOT, env=modelgw_env, stdout=subprocess.DEVNULL
            )
            if await process.wait() != 0:
                raise SystemExit(f"modelgw {' '.join(words)} failed")

        running: list[subprocess.Popen[bytes]] = []
        try:
            for name, (command, cwd, environment) in commands.items():
                with (logs / f"{name}.log").open("wb") as out:
                    running.append(
                        subprocess.Popen(  # noqa: ASYNC220, S603 (our own commands)
                            command, cwd=cwd, env=environment, stdout=out, stderr=subprocess.STDOUT
                        )
                    )
            await asyncio.gather(*(wait_for(url) for url in at.values()))
            traces = await scenario(c, operate, checks)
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
        text = {n: (logs / f"{n}.log").read_text("utf-8", "replace") for n in commands}
    everything = "".join(text.values())
    checks.add(
        "No token, question or payment content in any log",
        not any(x in everything for x in ("eyJ", QUESTION, "BEN_VER")),
    )
    checks.add(
        "The models saw only the gateway's own token", Models.tokens == {"Bearer provider-token"}
    )
    checks.add(
        "Only user tokens were exchanged, one audience per hop",
        {e[:2] for e in Entra.exchanges}
        == {
            (A2A_APP, AGENT_AUD),
            (AGENT_APP, MODEL_AUD),
            (AGENT_APP, MCP_AUD),
            (MCP_APP, PAY_AUD),
        },
    )
    # The Model Gateway's lines have fields of their own, so ``evidence`` does not read them.
    calls = [json.loads(x) for x in text["modelgw"].splitlines() if traces["alice"] in x]
    audit["alice"] += [{"service": "modelgw", **call} for call in calls]
    checks.add(
        "One trace ID joins the audit of all four services",
        {e["service"] for e in audit["alice"]} == {"a2a", "modelgw", "mcp", "payments"},
    )
    checks.add(
        "Each of its three model calls names model, policy and price version, and cost",
        len(calls) == 3
        and all(
            x.get(k)
            for x in calls
            for k in ("model", "deployment", "policy_version", "price_version", "cost_micro_usd")
        ),
    )
    failed = [r for r in checks.rows if not r["passed"]]
    print(f"{len(checks.rows) - len(failed)} of {len(checks.rows)} checks passed")
    if args.out:
        args.out.write_text(json.dumps({"checks": checks.rows, "audit": audit}, indent=2), "utf-8")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
