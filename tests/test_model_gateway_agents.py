"""The agents of this repository as callers of the Model Gateway (plan step G8). Their own tests run
through it with ``A2AGW_TEST_MODEL_GATEWAY=1``; here is what only exists in this mode."""

from __future__ import annotations

import asyncio
import json
import sys
from pathlib import Path
from typing import Any

import httpx2
import pytest

from tests.conftest import Keys
from tests.model_path import AUDIENCE, CLIENT, agents_registry, service

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "agents"))
from agent_context import BudgetExceeded, ContextOverflow, Unmetered  # noqa: E402
from agent_models import ModelGateway, Models, gateway_from  # noqa: E402
from chat_orchestrator.gateway import MODEL_TOKEN, model_token  # noqa: E402
from chat_orchestrator.planner import NoAgent, Planner, PlannerError, Said  # noqa: E402
from chat_orchestrator.server import app_from_env as chat_from_env  # noqa: E402
from chat_orchestrator.sign_in import EntraSignIn, SignInError  # noqa: E402
from openai import APIConnectionError, APIStatusError, AsyncOpenAI  # noqa: E402
from payment_hold.server import analyst_from_env  # noqa: E402
from payment_hold.user import ACTING_FOR, Caller, ExchangeFailed, user_model_token  # noqa: E402

URL = "https://models.example"
MACHINE = {"MODEL_GATEWAY_URL": URL, "MODEL_GATEWAY_SCOPE": "api://modelgw/.default"}
USER = {"MODEL_GATEWAY_URL": URL, "MODEL_GATEWAY_SCOPE": "api://modelgw/Models.Access"}


# --- configuration --------------------------------------------------------------------------


@pytest.mark.req("MGW-006")
def test_the_gateway_is_the_only_way_or_the_agent_does_not_start() -> None:
    assert (
        gateway_from({"MODEL_ENDPOINT": "https://m", "MODEL_DEPLOYMENT": "d"}, for_user=False)
        is None
    )
    assert gateway_from(MACHINE, for_user=False) == ModelGateway(
        URL, "api://modelgw/.default", "standard"
    )
    for name in ("MODEL_ENDPOINT", "MODEL_DEPLOYMENT", "MODEL_API_KEY"):
        with pytest.raises(ValueError, match=name):
            gateway_from({**MACHINE, name: "x"}, for_user=False)


@pytest.mark.req("MGW-006")
def test_both_agents_check_it_at_start(monkeypatch: pytest.MonkeyPatch) -> None:
    both = {**MACHINE, "MODEL_ENDPOINT": "https://m.example"}
    with pytest.raises(ValueError, match="not together"):
        chat_from_env({"CHAT_PUBLIC_URL": "https://chat.example", **both})
    for name, value in both.items():
        monkeypatch.setenv(name, value)
    with pytest.raises(ValueError, match="not together"):
        analyst_from_env()


@pytest.mark.parametrize(
    "url", ["http://models.example", "https://u:p@m.example", "https://m?x=1", "m"]
)
def test_the_address_must_be_plain_https(url: str) -> None:
    with pytest.raises(ValueError, match="https"):
        gateway_from({**MACHINE, "MODEL_GATEWAY_URL": url}, for_user=False)


@pytest.mark.req("MGW-002")
def test_the_scope_must_fit_who_is_calling() -> None:
    assert gateway_from(USER, for_user=True) is not None
    with pytest.raises(ValueError, match="delegated"):
        gateway_from(MACHINE, for_user=True)
    with pytest.raises(ValueError, match="as itself"):
        gateway_from(USER, for_user=False)


@pytest.mark.req("MGW-025")
def test_no_second_reservation() -> None:
    client: Any = object()
    with pytest.raises(ValueError, match="twice"):
        Models(client, "standard", gateway=True, budget=Unmetered())


# --- calls ----------------------------------------------------------------------------------


class Scripted:
    def __init__(self) -> None:
        self.requests: list[dict[str, Any]] = []
        self.message: dict[str, Any] = {"role": "assistant", "content": "ok"}

    async def __call__(self, request: httpx2.Request) -> httpx2.Response:
        self.requests.append(json.loads(request.content))
        choice = {"index": 0, "finish_reason": "stop", "message": self.message}
        return httpx2.Response(200, json={"id": "x", "model": "", "choices": [choice]})


def _through(tmp_path: Path, keys: Keys, provider: Any, **parts: Any) -> AsyncOpenAI:
    app = service(agents_registry(tmp_path), keys, provider, **parts)
    return AsyncOpenAI(
        base_url="http://mgw.test/v1",
        api_key=keys.token(CLIENT, aud=AUDIENCE),
        max_retries=0,
        http_client=httpx2.AsyncClient(transport=httpx2.ASGITransport(app=app)),
    )


@pytest.mark.req("MGW-006", "MGW-004")
async def test_the_planner_through_the_real_service(
    tmp_path: Path, keys: Keys, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("MODELGW_CALLER_DEMO_AGENT_CLIENT_ID", CLIENT)
    model, events = Scripted(), list[Any]()
    function = {"name": "no_agent", "arguments": '{"message": "Nobody does that."}'}
    call = {"id": "c1", "type": "function", "function": function}
    model.message = {"role": "assistant", "content": None, "tool_calls": [call]}
    planner = Planner(
        _through(tmp_path, keys, model, audit=events.append), "standard", gateway=True
    )
    assert await planner.decide([Said("user", "Book me a flight")], {}) == NoAgent(
        "Nobody does that."
    )
    (event,) = events
    assert (event.decision, event.purpose, event.profile) == (
        "allow",
        "agent-selection",
        "standard",
    )
    assert "flight" not in event.to_json()
    assert "gateway" not in model.requests[0] and model.requests[0]["model"] == "fixture-small"


async def _refusing(status: int, code: str) -> tuple[AsyncOpenAI, list[httpx2.Request]]:
    seen: list[httpx2.Request] = []

    def answer(request: httpx2.Request) -> httpx2.Response:
        seen.append(request)
        return httpx2.Response(status, json={"error": {"code": code, "message": "No."}})

    http = httpx2.AsyncClient(transport=httpx2.MockTransport(answer))
    return AsyncOpenAI(base_url=f"{URL}/v1", api_key="t", max_retries=0, http_client=http), seen


@pytest.mark.req("MGW-025", "MGW-026")
@pytest.mark.parametrize(
    ("status", "code", "error", "shown"),
    [
        (402, "budget_exceeded", BudgetExceeded, "budget_exceeded"),
        (413, "context_overflow", ContextOverflow, "context_overflow"),
        (403, "grant_refused", APIStatusError, "model_unavailable"),
        (503, "gateway_unavailable", APIStatusError, "model_unavailable"),
    ],
)
async def test_refusals_reach_the_agent_as_its_own_errors(
    status: int, code: str, error: type[Exception], shown: str
) -> None:
    client, seen = await _refusing(status, code)
    with pytest.raises(error):
        await Models(client, "standard", gateway=True, budget=None).complete(
            "agent-selection", messages=[]
        )
    with pytest.raises(PlannerError, match=shown):
        await Planner(client, "standard", gateway=True).decide([Said("user", "Hi")], {})
    keys = [r.headers["idempotency-key"] for r in seen]
    assert len(keys) == 2 == len(set(keys))


@pytest.mark.req("MGW-023", "SEC-001")
async def test_no_retry_and_no_redirect(monkeypatch: pytest.MonkeyPatch) -> None:
    async def token() -> str:
        return "t"

    client = ModelGateway(URL, "s", "standard").client(token)
    assert client.max_retries == 0
    assert client._client.follow_redirects is False  # pyright: ignore[reportPrivateUsage]
    await client.close()


@pytest.mark.req("MGW-006", "IDN-003")
async def test_the_gateway_is_woken_without_a_token_and_a_failure_is_silent() -> None:
    client, seen = await _refusing(503, "x")
    models = Models(client, "standard", gateway=True, budget=None)
    models.wake()
    models.wake()  # still on its way: no second request
    await asyncio.sleep(0.05)
    assert [(r.method, r.url.path) for r in seen] == [("GET", "/healthz")]
    assert "authorization" not in seen[0].headers and not seen[0].content

    def down(_: httpx2.Request) -> httpx2.Response:
        raise httpx2.ConnectError("down")

    broken = AsyncOpenAI(
        base_url=f"{URL}/v1",
        api_key="t",
        http_client=httpx2.AsyncClient(transport=httpx2.MockTransport(down)),
    )
    models = Models(broken, "standard", gateway=True, budget=None)
    models.wake()
    await asyncio.sleep(0.05)
    assert models._waking is not None  # pyright: ignore[reportPrivateUsage]
    assert models._waking.exception() is None  # pyright: ignore[reportPrivateUsage]


async def test_a_model_endpoint_is_not_woken() -> None:
    client, seen = await _refusing(400, "x")
    Models(client, "chat", budget=None).wake()
    await asyncio.sleep(0.05)
    assert seen == []


async def test_without_the_gateway_the_request_is_as_before() -> None:
    client, seen = await _refusing(400, "x")
    with pytest.raises(APIStatusError):
        await Models(client, "chat", budget=None).complete("agent-selection", messages=[])
    assert json.loads(seen[0].content) == {"model": "chat", "messages": []}
    assert "idempotency-key" not in seen[0].headers


# --- whose token ----------------------------------------------------------------------------


@pytest.mark.req("MGW-002", "IDN-006")
async def test_the_agent_asks_for_its_user_once_and_never_as_itself() -> None:
    exchanged: list[str] = []

    async def exchange(token: str) -> str:
        exchanged.append(token)
        return f"model-token-for-{token}"

    token = user_model_token(exchange)
    with pytest.raises(ExchangeFailed):
        await token()

    async def work(user: str) -> set[str]:
        ACTING_FOR.set(Caller("t", user, f"{user}-token", "limits"))
        found = set[str]()
        for _ in range(3):
            found.add(await token())
            await asyncio.sleep(0)
        return found

    got = await asyncio.gather(asyncio.create_task(work("a")), asyncio.create_task(work("b")))
    assert got == [{"model-token-for-a-token"}, {"model-token-for-b-token"}]
    assert sorted(exchanged) == ["a-token", "b-token"]


@pytest.mark.req("MGW-002")
async def test_a_failed_exchange_sends_nothing() -> None:
    async def exchange(token: str) -> str:
        raise ExchangeFailed("Entra did not issue a token for the next hop")

    client = ModelGateway(URL, "s", "standard").client(user_model_token(exchange))
    ACTING_FOR.set(Caller("t", "a", "a-token", "limits"))
    with pytest.raises((ExchangeFailed, APIConnectionError)):
        await Models(client, "standard", gateway=True, budget=None).complete("x", messages=[])
    await client.close()


@pytest.mark.req("MGW-002")
async def test_the_chat_has_no_model_token_of_its_own() -> None:
    with pytest.raises(RuntimeError):
        await model_token()
    MODEL_TOKEN.set("alice-token")
    assert await model_token() == "alice-token"


class App:
    """MSAL, as far as the sign-in uses it."""

    first: dict[str, Any]
    second: dict[str, Any] | None
    asked: list[Any]

    def acquire_token_by_auth_code_flow(self, *_: Any) -> dict[str, Any]:
        return self.first

    def get_accounts(self) -> list[Any]:
        return ["alice"]

    def acquire_token_silent(self, scopes: list[str], account: Any) -> dict[str, Any] | None:
        self.asked.append((scopes, account))
        return self.second


@pytest.mark.req("MGW-002")
async def test_sign_in_gets_both_tokens_or_fails(monkeypatch: pytest.MonkeyPatch) -> None:
    app = App()
    app.asked = []
    claims = {"oid": "alice", "tid": "t"}
    app.first = {"id_token_claims": claims, "access_token": "gateway-token", "expires_in": 3000}
    app.second = {"access_token": "model-token", "expires_in": 600}
    scope = "api://modelgw/Models.Access"
    sign_in = EntraSignIn("t", "chat", lambda: "mi", "api://gw/A2A.Access", scope)
    monkeypatch.setattr(sign_in, "_app", lambda: app)
    user = await sign_in.finish({}, {})
    assert (user.token, user.model_token) == ("gateway-token", "model-token")
    assert user.token_seconds == 600.0  # the session ends with the first token that ends
    assert "model-token" not in repr(user)
    assert app.asked == [([scope], "alice")]
    app.second = None
    with pytest.raises(SignInError):
        await sign_in.finish({}, {})


def test_the_package_knows_neither_gateway_service() -> None:
    text = (ROOT / "agents" / "agent_models" / "__init__.py").read_text(encoding="utf-8")
    assert "modelgw" not in text and "a2agw" not in text


@pytest.mark.req("MGW-006")
def test_the_wait_for_a_sleeping_gateway_is_a_setting_with_limits() -> None:
    def seconds(value: str) -> float:
        found = gateway_from({**MACHINE, "MODEL_GATEWAY_SECONDS": value}, for_user=False)
        assert found is not None
        return found.seconds

    assert (seconds(""), seconds("90")) == (35.0, 90.0)
    for value in ("5", "600", "nan"):
        with pytest.raises(ValueError, match="MODEL_GATEWAY_SECONDS"):
            seconds(value)
