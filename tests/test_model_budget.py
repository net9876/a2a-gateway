"""Money, grants and length of a request before a model is called (ADR 0018, ADR 0020)."""

from __future__ import annotations

import json
from collections.abc import Callable
from pathlib import Path
from typing import Any

import anyio
import httpx
import pytest
from sqlalchemy.ext.asyncio import AsyncEngine

from modelgw.budget import BudgetRefused, Reservation
from modelgw.config import Settings
from modelgw.errors import GatewayError
from modelgw.grants import A2AGateway, Grant, refused, unavailable
from modelgw.tokens import FILES, in_bytes, load
from tests.model_ledger import TestLedger
from tests.test_model_gateway import SECRET, TOOL, Gateway, Make
from tests.test_model_gateway import make as make  # pytest fixture
from tests.test_model_registry_db import engine as engine  # pytest fixture
from tests.test_model_routing import BAD, GOOD, LARGE, SMALL, _down, _profile, _says, _script

REQUIRED = _profile(budget="required")
WORDS: Any = {name: (lambda text: len(text.split())) for name in FILES}  # type: ignore[misc]


def _most(g: Gateway) -> int:
    reserved = g.events[-1].attempts[-1].reserved_micro_usd
    assert reserved is not None
    return reserved


# --- budget ---------------------------------------------------------------------------------


@pytest.mark.req("MGW-025")
async def test_reserved_in_full_and_settled_with_the_real_cost(
    make: Make, engine: AsyncEngine
) -> None:
    ledger = await TestLedger(engine).open(caller=1_000_000)
    g = make(REQUIRED, ledger=ledger, counters=WORDS)
    assert (await g.chat())[0] == 200
    (attempt,) = g.events[0].attempts
    assert (attempt.ledger, attempt.cost_micro_usd) == ("settled", 104)
    assert _most(g) >= 400  # 1000 tokens of answer alone cost 400
    assert await ledger.left("caller") == 1_000_000 - 104
    assert '"reserved_micro_usd"' in g.events[0].to_json()


@pytest.mark.req("MGW-005", "MGW-025")
async def test_no_money_means_no_call_and_the_key_stays_free(
    make: Make, engine: AsyncEngine
) -> None:
    ledger = await TestLedger(engine).open(caller=10)
    g = make(REQUIRED, ledger=ledger)
    headers = g.headers()
    status, body = await g.chat(headers)
    assert (status, body["error"]["code"]) == (402, "budget_exceeded")
    assert body["error"]["scope"] == "caller"
    assert g.provider.requests == []
    await ledger.open(caller=1_000_000)
    assert (await g.chat(headers))[0] == 200


@pytest.mark.req("MGW-025")
async def test_a_repeated_key_costs_nothing(make: Make, engine: AsyncEngine) -> None:
    ledger = await TestLedger(engine).open(caller=1_000_000)
    g = make(REQUIRED, ledger=ledger)
    headers = g.headers()
    assert [(await g.chat(headers))[0] for _ in range(2)] == [200, 409]
    assert await ledger.left("caller") == 1_000_000 - 104
    assert sorted(await ledger.states()) == ["released", "settled"]


@pytest.mark.req("MGW-025")
@pytest.mark.parametrize(
    ("fail", "state"),
    [
        (_down(500), "unknown"),
        (_down(429), "released"),
        (_down(401), "released"),
        (lambda: httpx.Response(200, text="?"), "unknown"),
    ],
)
async def test_what_a_failure_costs(make: Make, engine: AsyncEngine, fail: Any, state: str) -> None:
    ledger = await TestLedger(engine).open(caller=1_000_000)
    g = make(REQUIRED, ledger=ledger)
    g.provider.fail = fail
    await g.chat()
    assert await ledger.states() == [state]
    spent = _most(g) if state == "unknown" else 0
    assert await ledger.left("caller") == 1_000_000 - spent


@pytest.mark.req("MGW-025")
async def test_a_deadline_and_a_lost_caller_leave_it_spent(
    make: Make, engine: AsyncEngine, monkeypatch: pytest.MonkeyPatch
) -> None:
    from modelgw.providers.azure_openai import AzureOpenAI

    working = anyio.Event()

    async def slow(*_: Any) -> None:
        working.set()
        await anyio.sleep(30)

    monkeypatch.setattr(AzureOpenAI, "chat", slow)
    ledger = await TestLedger(engine).open(caller=1_000_000)
    g = make(REQUIRED, ledger=ledger)
    assert (await g.chat(gateway={"deadline_ms": 50}))[0] == 504
    working = anyio.Event()
    async with anyio.create_task_group() as tasks:
        tasks.start_soon(g.chat)
        await working.wait()
        tasks.cancel_scope.cancel()
    assert await ledger.states() == ["unknown", "unknown"]


@pytest.mark.req("MGW-025")
async def test_two_replicas_race_for_the_last_money(
    make: Make, engine: AsyncEngine, monkeypatch: pytest.MonkeyPatch
) -> None:
    from modelgw.providers.azure_openai import AzureOpenAI

    ledger = TestLedger(engine)
    one, two = make(REQUIRED, ledger=ledger), make(REQUIRED, ledger=TestLedger(engine))
    await ledger.open(caller=_cost_of(one) * 3 // 2)  # for one request, not for two
    real, second = AzureOpenAI.chat, anyio.Event()
    done: list[int] = []

    async def wait(self: Any, *args: Any) -> Any:
        await second.wait()  # nothing is settled before the other one has its answer
        return await real(self, *args)

    async def ask(g: Gateway) -> None:
        done.append((await g.chat())[0])
        second.set()

    monkeypatch.setattr(AzureOpenAI, "chat", wait)
    with anyio.fail_after(20):
        async with anyio.create_task_group() as tasks:
            tasks.start_soon(ask, one)
            tasks.start_soon(ask, two)
    assert done == [402, 200]
    assert len(one.provider.requests) + len(two.provider.requests) == 1


@pytest.mark.req("MGW-025")
async def test_the_same_attempt_reserves_once_and_all_scopes_or_none(engine: AsyncEngine) -> None:
    ledger = await TestLedger(engine).open(caller=100, task=10)
    with pytest.raises(BudgetRefused) as caught:
        await ledger.reserve(Reservation("a", ("caller:x", "task:y"), 20))
    assert caught.value.scope == "task"
    assert await ledger.left("caller") == 100
    for _ in range(2):
        await ledger.reserve(Reservation("b", ("caller:x", "task:y"), 10))
    assert (await ledger.left("caller"), await ledger.left("task")) == (90, 0)


def _cost_of(g: Gateway) -> int:
    """The highest cost of the request the tests send, counted in bytes."""
    body = {"messages": [{"role": "user", "content": SECRET}]}
    d = g.app.state.service.state.registry.deployments[SMALL]
    return int(d.price.most(in_bytes(json.dumps(body)) + 8, 1000))


@pytest.mark.req("MGW-021", "MGW-025")
async def test_each_attempt_has_its_own_reservation(make: Make, engine: AsyncEngine) -> None:
    ledger = await TestLedger(engine).open(caller=1_000_000)
    g = make(_profile("careful", budget="required"), ledger=ledger)
    _script(g, small=_says(SMALL, BAD), large=_says(LARGE, GOOD))
    assert (await g.chat(model="careful", tools=[TOOL]))[0] == 200
    costs = [a.cost_micro_usd or 0 for a in g.events[0].attempts]
    assert len(costs) == 2
    assert await ledger.states() == ["settled", "settled"]
    assert await ledger.left("caller") == 1_000_000 - sum(costs)


@pytest.mark.req("MGW-021", "MGW-025")
async def test_no_money_for_a_step_up_gives_the_first_answer(
    make: Make, engine: AsyncEngine
) -> None:
    ledger = await TestLedger(engine).open(caller=1_000)
    g = make(_profile("careful", budget="required"), ledger=ledger, counters=WORDS)
    asked = _script(g, small=_says(SMALL, BAD))
    status, body = await g.chat(model="careful", tools=[TOOL])
    assert (status, asked) == (200, [SMALL])
    assert body["gateway"]["check"] == "tool_arguments_invalid"
    assert body["gateway"]["reasons"] == ["cascade"]
    assert g.events[0].detail["no_step_up"] == ["budget_caller"]


class Broken:
    def __init__(self, *ok: str) -> None:
        self.ok = ok

    async def _do(self, name: str) -> None:
        if name not in self.ok:
            raise OSError("the ledger is gone")

    async def reserve(self, r: Reservation) -> None:
        await self._do("reserve")

    async def settle(self, id: str, micro_usd: int | None) -> None:
        await self._do("settle")

    async def release(self, id: str) -> None:
        await self._do("release")


@pytest.mark.req("MGW-005", "MGW-025")
async def test_a_ledger_that_does_not_answer(make: Make) -> None:
    g = make(REQUIRED, ledger=Broken())
    status, body = await g.chat()
    assert (status, body["error"]["code"]) == (503, "gateway_unavailable")
    assert g.provider.requests == []
    g = make(ledger=Broken())  # "measure" only takes notes
    assert (await g.chat())[0] == 200
    assert g.events[0].attempts[0].ledger == "failed"
    g = make(REQUIRED, ledger=Broken("reserve"))  # the answer is paid, so it is given
    assert (await g.chat())[0] == 200
    assert g.events[0].attempts[0].ledger == "failed"


@pytest.mark.req("MGW-021")
async def test_the_cost_of_one_request_is_bounded(make: Make) -> None:
    g = make(_profile(limits={"max_cost_micro_usd": 100}))
    status, body = await g.chat()  # 1000 tokens of answer could cost 400
    assert (status, body["error"]["reasons"]) == (422, ["cost_limit"])
    assert (await g.chat(max_completion_tokens=100))[0] == 200

    # The unknown cost of the first attempt counts in full against the second.
    two = {"max_attempts": 2, "max_cost_micro_usd": _cost_of(g) + 10}
    g = make(_profile(candidates=[SMALL, LARGE], limits=two))
    asked = _script(g, small=_down(500))
    assert (await g.chat())[0] == 502
    assert asked == [SMALL]
    assert "cost_limit" in g.events[0].detail["no_fallback"]


# --- grants ---------------------------------------------------------------------------------

USER = {"scp": "Models.Access", "oid": "user-1", "tid": "tenant-1"}
MINE = Grant("g-1", "root-1", "explain", "demo-agent-a2a", "user-1", "tenant-1")
VALUE = "signed-grant-value"


class Grants:
    def __init__(self, *answers: Grant | GatewayError) -> None:
        self.answers = list(answers)
        self.asked: list[str] = []

    async def status(self, value: str) -> Grant:
        self.asked.append(value)
        found = self.answers.pop(0) if len(self.answers) > 1 else self.answers[0]
        if isinstance(found, GatewayError):
            raise found
        return found


def _holder(edit: Callable[[Any], None] | None = None) -> Callable[[Any], None]:
    def change(items: Any) -> None:
        items["callers"]["demo-agent"].update(on_behalf_of=True, holder="demo-agent-a2a")
        if edit:
            edit(items)

    return change


@pytest.mark.req("MGW-002", "MGW-005")
@pytest.mark.parametrize("header", ["A2A-Gateway-Grant", "A2A-Gateway-Delegation"])
async def test_a_valid_grant_is_audited_and_pays(
    make: Make, engine: AsyncEngine, header: str
) -> None:
    ledger = await TestLedger(engine).open(task=10)
    check = Grants(MINE)
    g = make(_holder(REQUIRED), grant_check=check, ledger=ledger)
    status, body = await g.chat({**g.headers(**USER), header: VALUE})
    assert (status, body["error"]["scope"]) == (402, "task")
    await ledger.open(task=1_000_000)
    assert (await g.chat({**g.headers(**USER), header: VALUE}))[0] == 200
    e = g.events[-1]
    assert (e.grant, e.root_id, e.task) == ("g-1", "root-1", "explain")
    assert check.asked == [VALUE, VALUE]  # asked every time, never remembered
    assert VALUE not in e.to_json()


@pytest.mark.req("MGW-002", "MGW-005")
@pytest.mark.parametrize(
    ("answer", "status", "reason"),
    [
        (refused("grant_revoked"), 403, "grant_revoked"),
        (unavailable("grant_check_failed"), 503, "grant_check_failed"),
        (Grant("g", "r", "t", "other-agent", "user-1", "tenant-1"), 403, "grant_not_held"),
        (Grant("g", "r", "t", "demo-agent-a2a", "user-2", "tenant-1"), 403, "grant_other_user"),
        (Grant("g", "r", "t", "demo-agent-a2a", "user-1", "tenant-2"), 403, "grant_other_user"),
    ],
)
async def test_a_grant_that_opens_nothing(
    make: Make, answer: Any, status: int, reason: str
) -> None:
    g = make(_holder(), grant_check=Grants(answer))
    headers = {**g.headers(**USER), "A2A-Gateway-Grant": VALUE}
    assert (await g.chat(headers))[0] == status
    assert g.events[0].reason == reason
    assert g.provider.requests == []


@pytest.mark.req("MGW-005", "MGW-021")
async def test_a_task_that_ends_between_two_attempts(make: Make) -> None:
    two = _profile(candidates=[SMALL, LARGE], limits={"max_attempts": 2})
    g = make(_holder(two), grant_check=Grants(MINE, refused("grant_revoked")))
    asked = _script(g, small=_down(500))
    headers = {**g.headers(**USER), "A2A-Gateway-Grant": VALUE}
    status, body = await g.chat(headers)
    assert (status, body["error"]["code"], asked) == (403, "grant_refused", [SMALL])


async def test_two_grants_are_one_too_many(make: Make) -> None:
    g = make(_holder(), grant_check=Grants(MINE))
    both = {"A2A-Gateway-Grant": VALUE, "A2A-Gateway-Delegation": VALUE}
    assert (await g.chat({**g.headers(**USER), **both}))[0] == 400


@pytest.mark.req("MGW-005")
@pytest.mark.parametrize(
    ("status", "body", "code"),
    [
        (200, {"grant": "g", "root_id": "r", "task": "t"}, "gateway_unavailable"),
        (200, [], "gateway_unavailable"),
        (403, {"error": "forbidden"}, "gateway_unavailable"),
        (403, {"error": "grant_expired"}, "grant_refused"),
        (500, {}, "gateway_unavailable"),
        (302, {}, "gateway_unavailable"),
    ],
)
async def test_what_the_a2a_gateway_answers(status: int, body: Any, code: str) -> None:
    async def token() -> str:
        return "service-token"

    def reply(request: httpx.Request) -> httpx.Response:
        assert str(request.url) == "https://a2a.test/v1/grants/status"
        assert request.headers["authorization"] == "Bearer service-token"
        assert json.loads(request.content) == {"grant": VALUE}
        return httpx.Response(status, json=body, headers={"location": "https://evil.example"})

    async with httpx.AsyncClient(transport=httpx.MockTransport(reply)) as client:
        with pytest.raises(GatewayError) as caught:
            await A2AGateway(client, "https://a2a.test", token).status(VALUE)
    assert caught.value.code == code


def test_the_grant_address_is_checked() -> None:
    with pytest.raises(ValueError, match="https"):
        Settings(grants_url="http://a2a.example")


# --- length ---------------------------------------------------------------------------------


@pytest.mark.req("MGW-026")
async def test_a_long_request_is_refused_with_the_limit(make: Make) -> None:
    g = make(counters=WORDS)
    long = [{"role": "user", "content": "word " * 31_000}]
    status, body = await g.chat(messages=long)
    assert (status, body["error"]["code"]) == (413, "context_overflow")
    assert body["error"]["limit_tokens"] == 31_000
    assert g.provider.requests == []
    shorter = [{"role": "user", "content": "word " * 30_900}]
    assert (await g.chat(messages=shorter))[0] == 200
    # A shorter answer leaves more room. Nothing was cut.
    assert (await g.chat(messages=long, max_completion_tokens=100))[0] == 200
    assert g.provider.sent["messages"] == long


@pytest.mark.req("MGW-026")
async def test_without_its_file_an_encoding_is_counted_in_bytes(make: Make, tmp_path: Path) -> None:
    assert load(None) == {} == load(tmp_path)
    assert in_bytes("é") == 2
    g = make(tokenizer_dir=tmp_path)
    assert (await g.chat(messages=[{"role": "user", "content": "x" * 31_000}]))[0] == 413
