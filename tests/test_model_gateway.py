"""Model Gateway service: contract, identity, one call to a stand-in for Azure OpenAI."""

from __future__ import annotations

import copy
import json
from collections.abc import AsyncIterator, Callable
from pathlib import Path
from typing import Any

import httpx
import pytest
import yaml
from openai import AsyncOpenAI, ConflictError
from sqlalchemy.ext.asyncio import AsyncEngine

from modelgw.app import create_app
from modelgw.audit import ModelEvent
from modelgw.config import Settings
from modelgw.providers.azure_openai import AzureOpenAI
from modelgw.providers.bedrock import Bedrock
from modelgw.registry.manifests import read_documents
from tests.conftest import ISSUER, Keys
from tests.test_model_registry import SAMPLES
from tests.test_model_registry_db import engine as engine  # pytest fixture

AUDIENCE = "api://modelgw-test"
SECRET = "PAY-1042 belongs to Zyx"
TOOL = {
    "type": "function",
    "function": {
        "name": "get_payment",
        "description": "Reads a payment.",
        "strict": True,
        "parameters": {
            "type": "object",
            "properties": {"id": {"type": "string"}},
            "required": ["id"],
            "additionalProperties": False,
        },
    },
}
CALL = {
    "id": "call_abc-1",
    "type": "function",
    "function": {"name": "get_payment", "arguments": '{"id":  "PAY-1042"}'},
}


class Provider:
    """Stands in for Azure OpenAI. Keeps what it received."""

    def __init__(self) -> None:
        self.requests: list[httpx.Request] = []
        self.model = "fixture-small-1"
        self.message: dict[str, Any] = {"role": "assistant", "content": f"Answer: {SECRET}"}
        self.fail: Callable[[], httpx.Response] | None = None
        self.usage: dict[str, Any] | None = {
            "prompt_tokens": 1000,
            "completion_tokens": 100,
            "prompt_tokens_details": {"cached_tokens": 400},
        }

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        if self.fail is not None:
            return self.fail()
        choice = {"index": 0, "finish_reason": "stop", "message": self.message, "surprise": 1}
        body = {"id": "x", "model": self.model, "choices": [choice], "usage": self.usage}
        return httpx.Response(200, json=body)

    @property
    def sent(self) -> dict[str, Any]:
        return json.loads(self.requests[-1].content)


class Gateway:
    def __init__(self, http: httpx.AsyncClient, keys: Keys, provider: Provider, app: Any) -> None:
        self.http, self.keys, self.provider, self.app = http, keys, provider, app
        self.events: list[ModelEvent] = []
        self._n = 0

    def headers(self, client: str = "demo-client", **claims: Any) -> dict[str, str]:
        self._n += 1
        token = self.keys.token(client, **{"aud": AUDIENCE, **claims})
        return {"Authorization": f"Bearer {token}", "Idempotency-Key": f"key-{self._n:06}"}

    async def chat(
        self, headers: dict[str, str] | None = None, **fields: Any
    ) -> tuple[int, dict[str, Any]]:
        body = {"model": "standard", "messages": [{"role": "user", "content": SECRET}], **fields}
        resp = await self.http.post(
            "/v1/chat/completions", json=body, headers=headers or self.headers()
        )
        return resp.status_code, resp.json()


Make = Callable[..., Any]


@pytest.fixture
async def make(keys: Keys, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[Make]:
    monkeypatch.setenv("MODELGW_CALLER_DEMO_AGENT_CLIENT_ID", "demo-client")
    clients: list[httpx.AsyncClient] = []

    async def jwks() -> dict[str, Any]:
        return keys.jwks

    async def token() -> str:
        return "service-token"

    def build(
        edit: Callable[[Any], None] | None = None,
        bedrock: Any = None,
        grant_check: Any = None,
        ledger: Any = None,
        counters: Any = None,
        **settings: Any,
    ) -> Gateway:
        docs = copy.deepcopy(read_documents(SAMPLES))
        if edit:
            edit(docs.items)
        root = tmp_path / "models"
        for kind, group in docs.items.items():
            (root / kind).mkdir(parents=True, exist_ok=True)
            for name, doc in group.items():
                (root / kind / f"{name}.yaml").write_text(yaml.safe_dump(doc), encoding="utf-8")
        (root / "policy.yaml").write_text(yaml.safe_dump(docs.policy), encoding="utf-8")
        provider = Provider()
        upstream = httpx.AsyncClient(transport=httpx.MockTransport(provider))
        config = {
            "registry_dir": root,
            "allow_fixtures": True,
            "issuer": ISSUER,
            "audiences": [AUDIENCE],
            "admin_client_ids": ["host-app"],
            "endpoints": {
                "local-azure-openai": "https://models.test",
                "local-bedrock": "https://bedrock.test",
            },
            "registry_refresh_seconds": 3600,
            **settings,
        }
        adapters: dict[str, Any] = {"azure-openai": AzureOpenAI(upstream, token)}
        if bedrock is not None:
            adapters["bedrock"] = Bedrock(bedrock)
        events: list[ModelEvent] = []
        app = create_app(
            Settings(**config),
            jwks=jwks,
            adapters=adapters,
            audit=events.append,
            grant_check=grant_check,
            ledger=ledger,
            counters=counters,
        )
        http = httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://mgw.test")
        clients.extend([upstream, http])
        gateway = Gateway(http, keys, provider, app)
        gateway.events = events
        return gateway

    yield build
    for c in clients:
        await c.aclose()


def _code(answer: tuple[int, dict[str, Any]]) -> tuple[int, str]:
    return answer[0], answer[1]["error"]["code"]


@pytest.mark.req("MGW-001", "MGW-003")
async def test_answer_has_the_openai_shape_and_names_no_deployment(make: Make) -> None:
    g = make()
    status, body = await g.chat(max_completion_tokens=50)
    assert status == 200
    assert body["model"] == "standard"
    assert body["choices"] == [
        {
            "index": 0,
            "finish_reason": "stop",
            "message": {"role": "assistant", "content": f"Answer: {SECRET}"},
        }
    ]
    assert body["usage"]["total_tokens"] == 1100
    assert body["gateway"]["reasons"] == ["static"]
    assert "fixture-small" not in json.dumps(body)
    sent = g.provider.requests[0]
    assert str(sent.url) == "https://models.test/openai/v1/chat/completions"
    assert sent.headers["authorization"] == "Bearer service-token"
    assert g.provider.sent == {
        "model": "fixture-small",
        "messages": [{"role": "user", "content": SECRET}],
        "max_completion_tokens": 50,
    }


@pytest.mark.req("MGW-003")
async def test_tools_calls_and_ids_pass_unchanged(make: Make) -> None:
    g = make()
    g.provider.message = {"role": "assistant", "content": None, "tool_calls": [CALL]}
    history = [
        {"role": "user", "content": "hi"},
        {"role": "assistant", "content": None, "tool_calls": [CALL]},
        {"role": "tool", "tool_call_id": "call_abc-1", "content": "[]"},
    ]
    choice = {"type": "function", "function": {"name": "get_payment"}}
    status, body = await g.chat(messages=history, tools=[TOOL], tool_choice=choice)
    assert status == 200
    assert body["choices"][0]["message"]["tool_calls"] == [CALL]
    assert g.provider.sent["messages"] == history
    assert (g.provider.sent["tools"], g.provider.sent["tool_choice"]) == ([TOOL], choice)


@pytest.mark.req("MGW-003")
async def test_the_openai_client_works_with_it(make: Make) -> None:
    g = make()
    client = AsyncOpenAI(
        base_url="http://mgw.test/v1",
        api_key=g.keys.token("demo-client", aud=AUDIENCE),
        http_client=g.http,
    )

    async def ask() -> Any:
        return await client.chat.completions.create(
            model="standard",
            messages=[{"role": "user", "content": "hi"}],
            extra_headers={"Idempotency-Key": "same-key-1"},
        )

    assert (await ask()).usage.prompt_tokens == 1000
    with pytest.raises(ConflictError):  # and its own retries stay off
        await ask()
    assert len(g.provider.requests) == 1
    assert len(g.events) == 2


@pytest.mark.req("MGW-001", "MGW-003")
@pytest.mark.parametrize(
    ("fields", "code", "field"),
    [
        ({"endpoint": "https://evil.example"}, "unsupported_field", "endpoint"),
        ({"temperature": 1}, "unsupported_field", "temperature"),
        ({"gateway": {"task": "x"}}, "unsupported_field", "gateway/task"),
        ({"messages": [{"role": "user", "content": "x", "name": "n"}]}, None, "messages/0/name"),
        ({"messages": [{"role": "boss", "content": "x"}]}, "invalid_request", "messages/0/role"),
        ({"messages": []}, "invalid_request", "messages"),
        ({"max_completion_tokens": 1001}, "invalid_request", "max_completion_tokens"),
        ({"gateway": {"purpose": "other"}}, "invalid_request", "gateway/purpose"),
        ({"tool_choice": "auto"}, "invalid_request", "tools"),
    ],
)
async def test_what_is_not_in_the_contract_is_refused(
    make: Make, fields: dict[str, Any], code: str | None, field: str
) -> None:
    g = make()
    status, body = await g.chat(**fields)
    assert (status, body["error"]["code"]) == (400, code or "unsupported_field")
    assert body["error"]["field"] == field
    assert g.provider.requests == []


@pytest.mark.req("MGW-002")
@pytest.mark.parametrize(
    ("client", "claims", "reason"),
    [
        ("demo-client", {"aud": "api://a2agw-test"}, "wrong_audience"),
        ("somebody", {}, "unknown_caller"),
        ("demo-client", {"exp": 1}, "token_expired"),
        ("demo-client", {"scp": "Models.Access", "oid": "u"}, "caller_not_delegated"),
        ("host-app", {"scp": "Models.Access", "oid": "u"}, "unknown_caller"),
    ],
)
async def test_who_may_not_ask(
    make: Make, client: str, claims: dict[str, Any], reason: str
) -> None:
    g = make()
    assert _code(await g.chat(g.headers(client, **claims))) == (401, "unauthorized")
    assert (g.events[0].decision, g.events[0].reason) == ("deny", reason)
    assert g.provider.requests == []


@pytest.mark.req("MGW-002")
async def test_a_caller_for_users_needs_a_user(make: Make) -> None:
    g = make(lambda items: items["callers"]["demo-agent"].update(on_behalf_of=True))
    assert _code(await g.chat())[0] == 401
    assert g.events[0].reason == "user_required"
    user = {"scp": "Models.Access", "oid": "user-1", "tid": "tenant-1"}
    assert (await g.chat(g.headers(**user)))[0] == 200
    assert (g.events[1].user_id, g.events[1].tenant_id) == ("user-1", "tenant-1")


@pytest.mark.req("MGW-005")
@pytest.mark.parametrize("header", ["A2A-Gateway-Grant", "A2A-Gateway-Delegation"])
async def test_a_grant_is_never_ignored(make: Make, header: str) -> None:
    g = make()
    assert _code(await g.chat({**g.headers(), header: "x"})) == (503, "gateway_unavailable")
    assert g.provider.requests == []


@pytest.mark.req("MGW-005")
async def test_a_required_budget_without_ledger_stops_the_call(make: Make) -> None:
    g = make(lambda items: items["profiles"]["standard"].update(budget="required"))
    assert _code(await g.chat()) == (503, "gateway_unavailable")
    assert g.events[0].reason == "ledger_not_connected"
    assert g.provider.requests == []


def _deployment(**changes: Any) -> Callable[[Any], None]:
    return lambda items: items["deployments"]["fixture-small"].update(changes)


@pytest.mark.req("MGW-012", "MGW-020", "MGW-024")
@pytest.mark.parametrize(
    ("edit", "fields", "reason"),
    [
        (_deployment(state="pending"), {}, "not_approved"),
        (_deployment(max_data_class="public"), {}, "data_class"),
        (_deployment(purposes=["other"]), {}, "purpose"),
        (_deployment(endpoint="elsewhere"), {}, "not_connected"),
        (None, {"gateway": {"data_class": "restricted"}}, "residency"),
        (
            lambda items: items["models"]["fixture-small"].update(capabilities=["tools"]),
            {"tools": [TOOL]},
            "capability",
        ),
        (
            _deployment(
                evaluation={"status": "grandfathered", "reason": "x", "valid_until": "2020-01-01"}
            ),
            {},
            "evaluation_expired",
        ),
    ],
)
async def test_no_eligible_deployment_means_no_call(
    make: Make, edit: Any, fields: dict[str, Any], reason: str
) -> None:
    g = make(edit)
    status, body = await g.chat(**fields)
    assert (status, body["error"]["code"]) == (422, "no_eligible_deployment")
    assert reason in body["error"]["reasons"]
    assert reason in g.events[0].refused["fixture-small"]
    assert g.provider.requests == []


@pytest.mark.req("MGW-020")
async def test_a_request_cannot_lower_its_data_class(make: Make) -> None:
    g = make(_deployment(max_data_class="public"))
    assert (await g.chat(gateway={"data_class": "public"}))[0] == 422
    assert g.events[0].data_class == "internal"


@pytest.mark.req("MGW-001")
async def test_unknown_and_forbidden_profiles_look_the_same(make: Make) -> None:
    def other(items: Any) -> None:
        items["callers"]["other"] = {
            **items["callers"]["demo-agent"],
            "id": "other",
            "client_id_env": "OTHER_ID",
        }
        items["profiles"]["careful"]["callers"] = ["other"]

    g = make(other)
    a, b = await g.chat(model="careful"), await g.chat(model="nobody")
    assert _code(a) == _code(b) == (404, "unknown_profile")
    for _, body in (a, b):
        del body["error"]["decision_id"]
    assert a == b


@pytest.mark.req("MGW-023")
async def test_a_key_is_used_once_and_only_when_something_was_sent(make: Make) -> None:
    g = make()
    headers = g.headers()
    assert (await g.chat(headers, model="nobody"))[0] == 404
    assert (await g.chat(headers))[0] == 200
    assert _code(await g.chat(headers)) == (409, "already_dispatched")
    assert len(g.provider.requests) == 1
    del headers["Idempotency-Key"]
    assert _code(await g.chat(headers)) == (400, "invalid_request")


@pytest.mark.req("MGW-014")
async def test_another_model_than_registered_is_blocked(make: Make) -> None:
    g = make()
    g.provider.model = "fixture-small-2"
    status, body = await g.chat()
    assert (status, body["error"]["code"]) == (502, "provider_unavailable")
    assert SECRET not in json.dumps(body)
    assert g.events[0].reason == "model_mismatch"
    assert g.events[0].billed == "yes"
    assert _code(await g.chat()) == (422, "no_eligible_deployment")
    assert len(g.provider.requests) == 1


def _raise(exc: Exception) -> Callable[[], httpx.Response]:
    def fail() -> httpx.Response:
        raise exc

    return fail


def _status(code: int, error: str = "", **headers: str) -> Callable[[], httpx.Response]:
    body = {"error": {"code": error, "message": f"about {SECRET}"}}
    return lambda: httpx.Response(code, json=body, headers=headers)


@pytest.mark.req("MGW-003", "MGW-025")
@pytest.mark.parametrize(
    ("fail", "status", "code", "billed"),
    [
        (_status(429, **{"retry-after": "7"}), 429, "rate_limited", "no"),
        (_status(500), 502, "provider_unavailable", "unknown"),
        (_status(401), 502, "provider_unavailable", "no"),
        (_status(400, "content_filter"), 422, "content_filtered", "unknown"),
        (_status(400, "context_length_exceeded"), 413, "context_overflow", "no"),
        (_raise(httpx.ConnectError("x")), 502, "provider_unavailable", "no"),
        (_raise(httpx.ReadError("x")), 502, "provider_unavailable", "unknown"),
        (lambda: httpx.Response(200, text="?"), 502, "provider_unavailable", "unknown"),
    ],
)
async def test_provider_failures(
    make: Make, fail: Any, status: int, code: str, billed: str
) -> None:
    g = make()
    g.provider.fail = fail
    answer = await g.chat()
    assert _code(answer) == (status, code)
    assert SECRET not in json.dumps(answer[1])
    assert g.events[0].billed == billed
    assert len(g.provider.requests) == 1  # nobody repeats it


@pytest.mark.req("MGW-021", "MGW-025")
async def test_the_deadline_ends_the_call(make: Make, monkeypatch: pytest.MonkeyPatch) -> None:
    import anyio

    g = make()

    async def slow(*_: Any) -> None:
        await anyio.sleep(30)

    monkeypatch.setattr(AzureOpenAI, "chat", slow)
    assert _code(await g.chat(gateway={"deadline_ms": 20})) == (504, "deadline_exceeded")
    assert (g.events[0].billed, g.events[0].cost_micro_usd) == ("unknown", None)


@pytest.mark.req("MGW-004", "MGW-010")
async def test_the_audit_has_versions_and_cost_but_no_content(make: Make) -> None:
    g = make()
    headers = {**g.headers(), "traceparent": f"00-{'a' * 32}-{'b' * 16}-01"}
    await g.chat(headers, gateway={"correlation_id": "turn-1"})
    e = g.events[0]
    # fixture-small: 600 x 0.10 + 400 x 0.01 + 100 x 0.40 USD per million = 104
    assert (e.decision, e.cost_micro_usd, e.billed) == ("allow", 104, "yes")
    assert (e.profile, e.profile_version, e.policy_version, e.price_version) == (
        "standard",
        1,
        1,
        1,
    )
    assert (e.deployment, e.model, e.trace_id) == ("fixture-small", "fixture-small", "a" * 32)
    assert (e.caller, e.purpose, e.correlation_id) == ("demo-agent", "demo", "turn-1")
    line = e.to_json()
    assert SECRET not in line
    assert headers["Authorization"][7:] not in line
    assert headers["Idempotency-Key"] not in line


@pytest.mark.req("MGW-004")
async def test_a_schema_error_does_not_repeat_the_value(make: Make) -> None:
    g = make()
    _, body = await g.chat(messages=[{"role": "user", "content": {"secret": SECRET}}])
    assert body["error"]["code"] == "invalid_request"
    assert SECRET not in json.dumps(body)


@pytest.mark.req("MGW-025")
async def test_missing_usage_is_an_unknown_cost(make: Make) -> None:
    g = make()
    g.provider.usage = None
    status, body = await g.chat()
    assert status == 200
    assert "usage" not in body
    assert (g.events[0].billed, g.events[0].cost_micro_usd) == ("unknown", None)


async def test_a_large_body_is_refused(make: Make) -> None:
    g = make(max_request_bytes=50)
    assert _code(await g.chat()) == (413, "request_too_large")
    assert g.events[0].reason == "request_too_large"


@pytest.mark.req("MGW-001")
async def test_the_list_shows_only_what_the_caller_may_use(make: Make) -> None:
    g = make()
    resp = await g.http.get("/v1/models", headers=g.headers())
    data = {p["id"]: p for p in resp.json()["data"]}
    assert set(data) == {"standard", "careful"}
    assert data["standard"]["available"] is True
    assert data["standard"]["max_input_tokens"] == 31_000  # room for the answer is left
    assert "fixture-small" not in resp.text
    assert (await g.http.get("/v1/models")).status_code == 401


@pytest.mark.req("MGW-001")
@pytest.mark.parametrize(
    "url", ["http://models.example", "https://u:p@models.example", "https://models.example/?k=1"]
)
def test_endpoint_addresses_are_checked(url: str) -> None:
    with pytest.raises(ValueError, match="endpoint"):
        Settings(endpoints={"x": url})


# --- with a database ------------------------------------------------------------------------


@pytest.mark.req("MGW-013", "MGW-014", "MGW-023")
async def test_two_replicas_share_stops_and_keys(make: Make, engine: AsyncEngine) -> None:
    url = engine.url.render_as_string(hide_password=False)
    one, two = make(database_url=url), make(database_url=url)
    admin = one.headers("host-app", scp="Models.Access", oid="admin", roles=["Models.Admin"])
    async with (
        one.app.router.lifespan_context(one.app),
        two.app.router.lifespan_context(two.app),
    ):
        headers = one.headers()
        assert (await one.chat(headers))[0] == 200
        assert (await two.chat(headers))[0] == 409

        stop = {"kind": "deployment", "target": "fixture-small", "reason": "test"}
        assert (
            await one.http.post("/admin/v1/suspensions", json=stop, headers=one.headers())
        ).status_code == 403
        made = await one.http.post("/admin/v1/suspensions", json=stop, headers=admin)
        assert made.status_code == 200
        await two.app.state.service.state.refresh()
        assert (await one.chat())[0] == (await two.chat(two.headers()))[0] == 422
        shown = (await one.http.get("/admin/v1/registry", headers=admin)).json()
        assert shown["deployments"]["fixture-small"]["refused"] == ["suspended"]
        path = f"/admin/v1/suspensions/{made.json()['id']}"
        assert (await one.http.delete(path, headers=admin)).status_code == 200
        assert (await one.http.delete(path, headers=admin)).status_code == 404

        # An unexpected model stops the deployment on the other replica too.
        one.provider.model = "fixture-small-9"
        assert (await one.chat(one.headers()))[0] == 502
        await two.app.state.service.state.refresh()
        assert (await two.chat({**two.headers(), "Idempotency-Key": "fresh-key"}))[0] == 422


@pytest.mark.req("MGW-005")
async def test_no_registry_and_no_database_mean_no_call(make: Make, engine: AsyncEngine) -> None:
    g = make(database_url=engine.url.render_as_string(hide_password=False))
    assert (await g.http.get("/readyz")).status_code == 503
    assert (await g.http.get("/healthz")).status_code == 200
    assert (await g.chat())[0] == 401  # not started: no caller is known yet
    async with g.app.router.lifespan_context(g.app):
        assert (await g.http.get("/readyz")).status_code == 200

        async def broken(_: str) -> bool:
            raise OSError("database is gone")

        g.app.state.service.state.first_use = broken
        assert _code(await g.chat()) == (503, "gateway_unavailable")
    assert g.provider.requests == []
