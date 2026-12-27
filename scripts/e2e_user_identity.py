"""End-to-end proof of the user's identity across both gateways (ADR 0015), on this machine.

Real parts, each in its own process over HTTP: A2A Gateway, payment-hold agent in user mode,
MCP Gateway, the minibank-payments server. Stand-ins: Entra (JWKS and the on-behalf-of
exchange, with the checks that matter), the model, and MCP Gateway's policy engine (the test
double of its Rego baseline). Nothing leaves localhost; no Azure is used.

    uv run python scripts/e2e_user_identity.py --mcp-gateway ../mcp-gateway [--out trace.json]
"""

from __future__ import annotations

import argparse
import asyncio
import base64
import json
import os
import re
import subprocess
import sys
import tempfile
import textwrap
import threading
import time
import uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, ClassVar
from urllib.parse import parse_qs

import httpx
import jwt
from cryptography.hazmat.primitives.asymmetric import rsa
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from cryptography.hazmat.primitives.serialization import Encoding, NoEncryption, PrivateFormat
from jwt.algorithms import RSAAlgorithm

ROOT = Path(__file__).resolve().parents[1]
TENANT = "synthetic-tenant"
ALICE, BOB, CAROL = "alice", "bob", "carol"
A2A_AUD, AGENT_AUD = "api://a2agw", "api://a2agw-payment-hold-user"
MCP_AUD, PAY_AUD = "api://mcpgw-lab", "api://mcpgw-minibank-payments"
CHAT, A2A_APP, AGENT_APP, MCP_APP = "chat-app", "a2a-app", "agent-app", "mcp-app"
MACHINE = "machine-orchestrator"
ROLES = {
    ALICE: {A2A_AUD: ["A2a.Payments"], MCP_AUD: ["Mcp.Tools.Invoke", "Mcp.Payments.Lab"]},
    BOB: {A2A_AUD: ["A2a.Payments"], MCP_AUD: ["Mcp.Tools.Invoke", "Mcp.Payments.Lab"]},
    CAROL: {A2A_AUD: [], MCP_AUD: []},  # signed in, but not a payments user
}
KEY = rsa.generate_private_key(public_exponent=65537, key_size=2048)
ISSUER = ""  # set when the stand-in for Entra listens


def token(client: str, aud: str, user: str | None = None, scp: str | None = None, **kw: Any) -> str:
    now = int(time.time())
    claims: dict[str, Any] = {
        "iss": ISSUER,
        "aud": aud,
        "azp": client,
        "tid": TENANT,
        "oid": user or f"sp-{client}",
        "sub": user or client,
        "iat": now,
        "exp": now + 600,
        "roles": ROLES[user].get(aud, []) if user else ["Mcp.Tools.Invoke"],
    }
    if scp:
        claims["scp"] = scp
    return jwt.encode(claims | kw, KEY, algorithm="RS256", headers={"kid": "k1"})


class Entra(BaseHTTPRequestHandler):
    """JWKS, and on-behalf-of: the assertion must be a user's token made for the client that
    asks. One path per client: each knows its own audience."""

    audiences: ClassVar[dict[str, str]] = {A2A_APP: A2A_AUD, AGENT_APP: AGENT_AUD, MCP_APP: MCP_AUD}
    exchanges: ClassVar[list[tuple[str, str, str]]] = []

    def _json(self, status: int, body: dict[str, Any]) -> None:
        data = json.dumps(body).encode()
        self.send_response(status)
        self.send_header("content-type", "application/json")
        self.send_header("content-length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def do_GET(self) -> None:
        jwk = json.loads(RSAAlgorithm.to_jwk(KEY.public_key()))
        self._json(200, {"keys": [jwk | {"kid": "k1", "use": "sig", "alg": "RS256"}]})

    def do_POST(self) -> None:
        raw = self.rfile.read(int(self.headers["content-length"]))
        form = {k: v[0] for k, v in parse_qs(raw.decode()).items()}
        client = form["client_id"]
        try:
            who = jwt.decode(
                form["assertion"],
                KEY.public_key(),
                algorithms=["RS256"],
                audience=self.audiences[client],
            )
        except jwt.PyJWTError:
            return self._json(400, {"error": "invalid_grant"})
        if "scp" not in who or form["client_assertion"] != f"proof-of-{client}":
            return self._json(400, {"error": "invalid_grant"})
        aud, _, name = form["scope"].rpartition("/")
        Entra.exchanges.append((client, aud, who["oid"]))
        new = token(client, aud, who["oid"], name)
        self._json(200, {"access_token": new, "expires_in": 600})

    def log_message(self, format: str, *args: Any) -> None: ...


class Model(BaseHTTPRequestHandler):
    """Reads the payment and answers with what it saw."""

    def do_POST(self) -> None:
        body = json.loads(self.rfile.read(int(self.headers["content-length"])))
        tools = [m for m in body["messages"] if m["role"] == "tool"]
        asked = next(m["content"] for m in body["messages"] if m["role"] == "user")
        message: dict[str, Any] = {"role": "assistant", "content": "Done."}
        if not tools:
            payment = re.findall(r"PAY-\d{4}", asked)[0]
            function = {"name": "get_payment", "arguments": json.dumps({"payment_id": payment})}
            call = {"id": "c", "type": "function", "function": function}
            message = {"role": "assistant", "content": None, "tool_calls": [call]}
        choice = {"index": 0, "message": message, "finish_reason": "stop"}
        answer = {"id": "x", "object": "chat.completion", "created": 0, "model": "m"}
        data = json.dumps(answer | {"choices": [choice]}).encode()
        self.send_response(200)
        self.send_header("content-type", "application/json")
        self.send_header("content-length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def log_message(self, format: str, *args: Any) -> None: ...


# --- The programs of the chain; settings arrive as JSON in E2E ------------------------------------

A2A_GATEWAY = """
import json, os
from dataclasses import replace
from pathlib import Path
import httpx, uvicorn
from pydantic import SecretStr
from a2agw.app import create_app
from a2agw.config import Settings
from a2agw.identity.on_behalf_of import EntraOnBehalfOf
from a2agw.registry.manifests import load_registry
c = json.loads(os.environ["E2E"])
registry = load_registry(Path("deploy/lab/registry"))
agent = replace(registry.agents["payment-hold-user"], state="approved",
                endpoint=c["agent"], card_url=c["agent"] + ".well-known/agent-card.json",
                card_sha256=c["pin"])
registry = replace(registry, agents={"payment-hold-user": agent})
async def proof(): return "proof-of-a2a-app"
app = create_app(
    Settings(public_url=c["a2a"], issuer=c["issuer"], jwks_url=c["entra"], audiences=["api://a2agw"],
             audit_chain=False, delegation_key=SecretStr(c["seed"])),
    registry=registry,
    token_exchanger=EntraOnBehalfOf(token_url=c["entra"], client_id="a2a-app", client_assertion=proof),
)
import logging; logging.basicConfig(level=logging.INFO, format="%(message)s")
uvicorn.run(app, port=c["ports"][0], log_level="warning")
"""

AGENT = """
import json, os, sys
sys.path.insert(0, "agents")
import jwt, uvicorn
from openai import AsyncOpenAI
from payment_hold.analyst import Analyst
from payment_hold.server import create_user_app
from payment_hold.user import TokenRules, entra_exchange, user_tools
c = json.loads(os.environ["E2E"])
async def proof(): return "proof-of-agent-app"
exchange = entra_exchange(token_url=c["entra"], client_id="agent-app",
                          scope="api://mcpgw-lab/Mcp.Access", client_assertion=proof)
keys = jwt.PyJWKClient(c["entra"])
app = create_user_app(
    c["agent"],
    Analyst(AsyncOpenAI(base_url=c["model"], api_key="x"), "m", user_tools(c["mcp"], exchange)),
    TokenRules(c["issuer"], "api://a2agw-payment-hold-user", "a2a-app"),
    lambda t: keys.get_signing_key_from_jwt(t).key,
)
uvicorn.run(app, port=c["ports"][1], log_level="warning")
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
os.environ["MCPGW_AGENT_PAYMENT_HOLD_USER_CLIENT_ID"] = "agent-app"
os.environ["MCPGW_AGENT_PAYMENT_HOLD_CLIENT_ID"] = "machine-orchestrator"
registry = load_registry(Path("registry"))
server = replace(registry.servers["minibank-payments"], state="approved", url=c["payments"],
                 allowed_hosts=("127.0.0.1",))
registry.servers = {"minibank-payments": server}
async def proof(): return "proof-of-mcp-app"
app = create_app(
    Settings(tenant_id="synthetic-tenant", issuer=c["issuer"], jwks_url=c["entra"],
             audience=["api://mcpgw-lab"], resource_url=c["mcp"], allowed_hosts=["127.0.0.1:*"],
             drift_check_seconds=0, delegation_issuer=c["a2a"], delegation_audience="api://mcpgw-lab",
             delegation_keys={"a2agw-1": c["public"]}),
    registry=registry, pdp=FakePdp(),
    token_exchanger=EntraOnBehalfOf(token_url=c["entra"], client_id="mcp-app", client_assertion=proof),
)
uvicorn.run(app, port=c["ports"][2], log_level="warning")
"""


def serve(handler: type[BaseHTTPRequestHandler]) -> str:
    server = ThreadingHTTPServer(("127.0.0.1", 0), handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    return f"http://127.0.0.1:{server.server_port}"


def free_ports(count: int) -> list[int]:
    import socket

    sockets = [socket.socket() for _ in range(count)]
    for s in sockets:
        s.bind(("127.0.0.1", 0))
    ports = [s.getsockname()[1] for s in sockets]
    for s in sockets:
        s.close()
    return ports


def venv_python(repo: Path) -> str:
    windows, posix = repo / ".venv/Scripts/python.exe", repo / ".venv/bin/python"
    return str(windows if windows.exists() else posix)


async def wait_for(url: str) -> None:
    async with httpx.AsyncClient(timeout=2) as http:
        for _ in range(120):
            try:
                await http.get(url)
                return
            except httpx.HTTPError:
                await asyncio.sleep(0.5)
    raise SystemExit(f"{url} did not start; see the logs")


class Checks:
    def __init__(self) -> None:
        self.rows: list[dict[str, Any]] = []

    def add(self, name: str, ok: bool, trace: str | None = None) -> None:
        self.rows.append({"check": name, "passed": ok, "trace_id": trace})
        print(f"{'PASS' if ok else 'FAIL'}  {name}")


async def scenario(c: dict[str, Any], checks: Checks) -> dict[str, str]:
    base, mcp = c["a2a"], c["mcp"]
    traces: dict[str, str] = {}
    async with httpx.AsyncClient(timeout=60) as http:

        async def rpc(bearer: str, method: str, params: Any, label: str = "") -> httpx.Response:
            trace = uuid.uuid4().hex
            if label:
                traces[label] = trace
            return await http.post(
                f"{base}/agents/payment-hold-user",
                json={"jsonrpc": "2.0", "id": 1, "method": method, "params": params},
                headers={
                    "authorization": f"Bearer {bearer}",
                    "a2a-version": "1.0",
                    "traceparent": f"00-{trace}-{'1' * 16}-01",
                },
            )

        def ask(**ids: str) -> dict[str, Any]:
            parts = [{"text": "Why is PAY-1042 held?"}]
            return {
                "message": {"messageId": uuid.uuid4().hex, "role": "ROLE_USER", "parts": parts}
                | ids
            }

        def user(name: str, **kw: Any) -> str:
            return token(CHAT, A2A_AUD, name, "A2A.Access", **kw)

        alice = await rpc(user(ALICE), "SendMessage", ask(), "alice")
        checks.add(
            "Alice reads PAY-1042 through the whole chain",
            "BEN_VERIFICATION" in alice.text,
            traces["alice"],
        )
        bob = await rpc(user(BOB), "SendMessage", ask(), "bob")
        checks.add(
            "Bob uses the same agent and tool, the payment server refuses him the record",
            "No record could be read" in bob.text and "BEN_VERIFICATION" not in bob.text,
            traces["bob"],
        )
        carol = await rpc(user(CAROL), "SendMessage", ask(), "carol")
        checks.add(
            "Carol cannot call the agent directly (404)", carol.status_code == 404, traces["carol"]
        )
        for name, visible in ((ALICE, 200), (CAROL, 404)):
            card = await http.get(
                f"{base}/agents/payment-hold-user/.well-known/agent-card.json",
                headers={"authorization": f"Bearer {user(name)}"},
            )
            checks.add(f"Discovery for {name}: {visible}", card.status_code == visible)

        task = alice.json()["result"]["task"]
        for method, params in (
            ("GetTask", {"id": task["id"]}),
            ("SendMessage", ask(taskId=task["id"], contextId=task["contextId"])),
        ):
            other = await rpc(user(BOB), method, params)
            checks.add(
                f"Bob cannot reuse Alice's task ({method})",
                "error" in other.json() and "BEN_VERIFICATION" not in other.text,
            )

        for name, bearer in (
            (
                "allowed user through an unregistered app",
                token("evil", A2A_AUD, ALICE, "A2A.Access"),
            ),
            ("app-only token of the chat app", token(CHAT, A2A_AUD)),
            ("expired user token", user(ALICE, exp=int(time.time()) - 600)),
            ("token made for another API", token(CHAT, MCP_AUD, ALICE, "A2A.Access")),
        ):
            answer = await rpc(bearer, "SendMessage", ask())
            checks.add(f"Refused: {name}", answer.status_code == 401)

        answers = await asyncio.gather(
            *(rpc(user(u), "SendMessage", ask()) for u in [ALICE, BOB] * 6)
        )
        leaked = ["BEN_VERIFICATION" in a.text for a in answers]
        checks.add("12 concurrent calls never mix the two users", leaked == [True, False] * 6)

        # Straight at the MCP Gateway, as a compromised agent would try.
        def limits(who: str = ALICE, **kw: Any) -> str:
            now = int(time.time())
            tools = ["minibank-payments.get_payment"]
            claims = {"iss": base, "aud": MCP_AUD, "iat": now, "exp": now + 300, "jti": "j"}
            claims |= {"tid": TENANT, "sub": who, "actor": AGENT_APP, "origin": "lab-chat-user"}
            claims |= {"chain": "manual", "tools": tools} | kw
            key = Ed25519PrivateKey.from_private_bytes(base64.urlsafe_b64decode(c["seed"] + "="))
            head = {"kid": "a2agw-1", "typ": "a2a-delegation+jwt"}
            return jwt.encode(claims, key, algorithm="EdDSA", headers=head)

        agent_for_alice = token(AGENT_APP, MCP_AUD, ALICE, "Mcp.Access")
        for name, bearer, header, expected in (
            ("valid limits (control)", agent_for_alice, limits(), "BEN_VERIFICATION"),
            ("without signed limits", agent_for_alice, None, "delegation_missing"),
            ("limits that exclude the tool", agent_for_alice, limits(tools=[]), "delegation_limit"),
            ("expired limits", agent_for_alice, limits(iat=1, exp=2), "delegation_expired"),
            (
                "Bob's limits with Alice's token",
                agent_for_alice,
                limits(BOB),
                "delegation_not_bound",
            ),
            (
                "the agent without a user",
                token(AGENT_APP, MCP_AUD),
                limits(),
                "delegation_user_missing",
            ),
            ("the machine-only agent", token(MACHINE, MCP_AUD), None, "Denied by policy"),
        ):
            text = await mcp_call(mcp, bearer, header)
            ok = expected in text and (expected == "BEN_VERIFICATION" or "BEN_VER" not in text)
            checks.add(f"MCP Gateway, {name}: {expected}", ok)

        # Straight at the payment server.
        for name, bearer in (
            ("no token", None),
            ("the MCP Gateway without a user", token(MCP_APP, PAY_AUD)),
            (
                "Alice's token issued to another app",
                token(AGENT_APP, PAY_AUD, ALICE, "Payments.Read"),
            ),
        ):
            text = await mcp_call(c["payments"], bearer, None, tool="get_payment")
            checks.add(f"Payment server refuses {name}", "BEN_VERIFICATION" not in text)
    return traces


async def mcp_call(
    url: str, bearer: str | None, limits: str | None, tool: str = "minibank-payments.get_payment"
) -> str:
    import httpx2
    from mcp import Client
    from mcp.client.streamable_http import streamable_http_client

    headers = {"authorization": f"Bearer {bearer}"} if bearer else {}
    if limits:
        headers["a2a-gateway-delegation"] = limits
    try:
        async with (
            httpx2.AsyncClient(headers=headers, timeout=30) as http,
            Client(streamable_http_client(url, http_client=http), cache=None) as client,
        ):
            return str(await client.call_tool(tool, {"payment_id": "PAY-1042"}))
    except BaseExceptionGroup as group:
        exc: BaseException = group
        while isinstance(exc, BaseExceptionGroup):
            exc = exc.exceptions[0]
        return f"{exc} {getattr(getattr(exc, 'error', None), 'data', '')}"
    except Exception as exc:
        return f"{exc} {getattr(getattr(exc, 'error', None), 'data', '')}"


def evidence(logs: Path, traces: dict[str, str]) -> dict[str, list[dict[str, Any]]]:
    """Each service's own audit lines for the same trace, in the order of the chain."""
    found: dict[str, list[dict[str, Any]]] = {who: [] for who in traces}
    for name in ("a2a", "mcp", "payments"):
        for line in (
            (logs / f"{name}.log").read_text(encoding="utf-8", errors="replace").splitlines()
        ):
            start = line.find("{")
            try:
                event = json.loads(line[start:]) if start >= 0 else {}
            except ValueError:
                continue
            for who, trace in traces.items():
                if event.get("trace_id") == trace:
                    keep = (
                        "event",
                        "method",
                        "decision",
                        "caller",
                        "agent_name",
                        "user_id",
                        "tenant",
                    )
                    keep += (
                        "tenant_id",
                        "actor",
                        "tool",
                        "alias",
                        "policy_id",
                        "root_id",
                        "detail",
                    )
                    kept = {k: event[k] for k in keep if event.get(k)}
                    kept.get("detail", {}).pop("timing_ms", None)
                    found[who].append({"service": name, **kept})
    return found


async def main() -> int:
    global ISSUER
    parser = argparse.ArgumentParser()
    parser.add_argument("--mcp-gateway", type=Path, required=True, help="checkout with its .venv")
    parser.add_argument("--out", type=Path, default=None, help="write checks and audit as JSON")
    args = parser.parse_args()
    mcp_repo = args.mcp_gateway.resolve()

    entra, model = serve(Entra), serve(Model)
    ISSUER = f"{entra}/{TENANT}/v2.0"
    ports = free_ports(4)
    seed_key = Ed25519PrivateKey.generate()
    raw = seed_key.private_bytes(Encoding.Raw, PrivateFormat.Raw, NoEncryption())
    seed = base64.urlsafe_b64encode(raw).decode().rstrip("=")
    sys.path.insert(0, str(ROOT / "agents"))
    from a2a.server.request_handlers.response_helpers import agent_card_to_dict
    from payment_hold.server import make_card

    from a2agw.identity.on_behalf_of import DelegationSigner
    from a2agw.registry.cards import card_pin

    c: dict[str, Any] = {
        "entra": f"{entra}/{TENANT}/keys",
        "issuer": ISSUER,
        "model": f"{model}/v1/",
        "a2a": f"http://127.0.0.1:{ports[0]}",
        "agent": f"http://127.0.0.1:{ports[1]}/",
        "mcp": f"http://127.0.0.1:{ports[2]}/mcp",
        "payments": f"http://127.0.0.1:{ports[3]}/mcp",
        "ports": ports,
        "seed": seed,
        "public": DelegationSigner(seed, key_id="k", issuer="i").public_key(),
    }
    c["pin"] = card_pin(agent_card_to_dict(make_card(c["agent"])))
    env = {**os.environ, "E2E": json.dumps(c), "PYTHONUNBUFFERED": "1", "PYTHONIOENCODING": "utf-8"}
    env |= {
        "A2AGW_CALLER_LAB_CHAT_USER_CLIENT_ID": CHAT,
        "A2AGW_CALLER_LAB_ORCHESTRATOR_CLIENT_ID": MACHINE,
        "A2AGW_PAYMENT_HOLD_USER_CLIENT_ID": AGENT_APP,
    }
    payments_env = env | {
        "PAYMENTS_AUTHORITY": entra,
        "PAYMENTS_TENANT_ID": TENANT,
        "PAYMENTS_AUDIENCE": PAY_AUD,
        "PAYMENTS_ACTORS": MCP_APP,
        "PAYMENTS_READERS": json.dumps({"PAY-1042": [f"{TENANT}/{ALICE}"]}),
        "PORT": str(ports[3]),
    }
    server = mcp_repo / "servers" / "minibank-payments"
    uv = os.environ.get("UV", "uv")
    payments = [uv, "run", "--no-project", "--isolated", "--python", "3.12"]
    payments += ["--with-requirements", str(server / "requirements.txt")]
    payments += ["python", str(server / "server.py")]
    commands: dict[str, tuple[list[str], Path, dict[str, str]]] = {
        "a2a": ([sys.executable, "-c", textwrap.dedent(A2A_GATEWAY)], ROOT, env),
        "agent": ([sys.executable, "-c", textwrap.dedent(AGENT)], ROOT, env),
        "mcp": ([venv_python(mcp_repo), "-c", textwrap.dedent(MCP_GATEWAY)], mcp_repo, env),
        "payments": (payments, ROOT, payments_env),
    }
    checks = Checks()
    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as folder:
        logs = Path(folder)
        running: list[subprocess.Popen[bytes]] = []
        try:
            for name, (command, cwd, environment) in commands.items():
                with (logs / f"{name}.log").open("wb") as out:
                    running.append(
                        subprocess.Popen(  # noqa: ASYNC220, S603 (our own commands)
                            command, cwd=cwd, env=environment, stdout=out, stderr=subprocess.STDOUT
                        )
                    )
            await asyncio.gather(*(wait_for(c[k]) for k in ("a2a", "agent", "mcp", "payments")))
            traces = await scenario(c, checks)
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
        "No token and no payment content in any log", "eyJ" not in text and "BEN_VER" not in text
    )
    checks.add(
        "Only user tokens were exchanged, one audience per hop",
        {e[:2] for e in Entra.exchanges}
        == {(A2A_APP, AGENT_AUD), (AGENT_APP, MCP_AUD), (MCP_APP, PAY_AUD)},
    )
    joined = {e["service"] for e in audit["alice"]}
    checks.add(
        "One trace ID joins the audit of all three services", joined == {"a2a", "mcp", "payments"}
    )
    failed = [r for r in checks.rows if not r["passed"]]
    print(f"{len(checks.rows) - len(failed)} of {len(checks.rows)} checks passed")
    if args.out:
        args.out.write_text(json.dumps({"checks": checks.rows, "audit": audit}, indent=2), "utf-8")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
