"""Routing: which deployment, step up, fallback, limits and circuit breaker (ADR 0020)."""

from __future__ import annotations

import json
from collections.abc import Callable
from typing import Any

import anyio
import httpx
import pytest
from sqlalchemy.ext.asyncio import AsyncEngine

from modelgw.limits import WINDOW, Limits
from modelgw.registry.manifests import Deployment, ManifestError
from modelgw.verify import problem
from tests.test_model_gateway import CALL, TOOL, Gateway, Make
from tests.test_model_gateway import make as make  # pytest fixture
from tests.test_model_gateway_streams import SCHEMA, TEXT, Lines, _events
from tests.test_model_registry_db import engine as engine  # pytest fixture

SMALL, LARGE = "fixture-small", "fixture-large"
Reply = Callable[[], httpx.Response]
GOOD = {**CALL, "function": {"name": "get_payment", "arguments": '{"id": "PAY-1"}'}}
BAD = {**CALL, "function": {"name": "get_payment", "arguments": '{"payment": 1}'}}


def _says(model: str, *calls: Any, content: str | None = None) -> Reply:
    message: dict[str, Any] = {"role": "assistant", "content": content}
    choice = {"finish_reason": "stop", "message": message}
    if calls:
        message["tool_calls"], choice["finish_reason"] = list(calls), "tool_calls"
    usage = {"prompt_tokens": 1000, "completion_tokens": 100}
    body = {"model": f"{model}-1", "choices": [choice], "usage": usage}
    return lambda: httpx.Response(200, json=body)


def _down(status: int = 500, **headers: str) -> Reply:
    return lambda: httpx.Response(status, json={}, headers=headers)


def _script(g: Gateway, **replies: Reply) -> list[str]:
    """What each deployment answers. The list tells who was asked, in order."""
    asked: list[str] = []
    named = {SMALL: replies.get("small"), LARGE: replies.get("large")}

    def reply() -> httpx.Response:
        name = g.provider.sent["model"]
        asked.append(name)
        found = named[name]
        assert found is not None, f"{name} should not have been asked"
        return found()

    g.provider.fail = reply
    return asked


def _profile(name: str = "standard", **changes: Any) -> Callable[[Any], None]:
    def edit(items: Any) -> None:
        old = items["profiles"][name]
        limits = {**old["limits"], **changes.get("limits", {})}
        items["profiles"][name] = {**old, **changes, "limits": limits}

    return edit


TWO = _profile(candidates=[SMALL, LARGE], limits={"max_attempts": 2})


def _reasons(body: dict[str, Any]) -> tuple[list[str], int]:
    return body["gateway"]["reasons"], body["gateway"]["attempts"]


# --- step up --------------------------------------------------------------------------------


@pytest.mark.req("MGW-021", "MGW-022")
async def test_a_wrong_form_steps_up_once(make: Make) -> None:
    g = make()
    asked = _script(g, small=_says(SMALL, BAD), large=_says(LARGE, GOOD))
    status, body = await g.chat(model="careful", tools=[TOOL])
    assert (status, asked) == (200, [SMALL, LARGE])
    assert _reasons(body) == (["cascade", "escalated_schema"], 2)
    assert body["choices"][0]["message"]["tool_calls"] == [GOOD]
    assert "check" not in body["gateway"]
    e = g.events[0]
    assert (e.deployment, e.decision, e.billed) == (LARGE, "allow", "yes")
    assert [(a.why, a.deployment, a.check) for a in e.attempts] == [
        ("first", SMALL, "tool_arguments_invalid"),
        ("step_up", LARGE, None),
    ]
    costs = [a.cost_micro_usd for a in e.attempts]
    assert None not in costs
    assert e.cost_micro_usd == sum(c or 0 for c in costs)
    assert "PAY-1" not in e.to_json()
    assert len(g.events) == 1


@pytest.mark.req("MGW-022")
async def test_a_good_answer_stays_with_the_small_model(make: Make) -> None:
    g = make()
    asked = _script(g, small=_says(SMALL, GOOD))
    _, body = await g.chat(model="careful", tools=[TOOL])
    assert asked == [SMALL]
    assert _reasons(body) == (["cascade"], 1)


@pytest.mark.req("MGW-022")
@pytest.mark.parametrize("large", [_says(LARGE, BAD), _down(500), _down(401)])
async def test_an_answer_of_the_wrong_form_says_so(make: Make, large: Reply) -> None:
    g = make()
    asked = _script(g, small=_says(SMALL, BAD), large=large)
    status, body = await g.chat(model="careful", tools=[TOOL])
    assert (status, asked) == (200, [SMALL, LARGE])
    assert body["gateway"]["check"] == "tool_arguments_invalid"


@pytest.mark.req("MGW-020", "MGW-021")
async def test_a_step_up_passes_the_filters_again(make: Make) -> None:
    g = make(lambda items: items["deployments"][LARGE].update(max_data_class="public"))
    asked = _script(g, small=_says(SMALL, BAD))
    _, body = await g.chat(model="careful", tools=[TOOL])
    assert asked == [SMALL]
    assert body["gateway"]["check"] == "tool_arguments_invalid"
    assert "data_class" in g.events[0].detail["no_step_up"]


@pytest.mark.req("MGW-013", "MGW-021")
async def test_a_stop_during_the_first_attempt_counts_for_the_second(make: Make) -> None:
    g = make(TWO)
    state = g.app.state.service.state

    def stopped() -> httpx.Response:
        state._registry = state._registry.with_suspensions(frozenset({("caller", "demo-agent")}))
        return httpx.Response(500, json={})

    asked = _script(g, small=stopped)
    assert (await g.chat())[0] == 502
    assert asked == [SMALL]


@pytest.mark.req("MGW-022")
async def test_the_caller_steps_up_once_from_its_own_decision(make: Make) -> None:
    g = make()
    asked = _script(g, small=_says(SMALL, GOOD), large=_says(LARGE, GOOD))
    _, first = await g.chat(model="careful", tools=[TOOL])
    decision = {"escalate_from": first["gateway"]["decision_id"]}

    user = g.headers(scp="Models.Access", oid="user-1", tid="tenant-1")
    assert (await g.chat(user, model="careful", gateway=decision))[0] == 401
    _, body = await g.chat(model="standard", gateway=decision)
    assert body["error"]["field"] == "gateway/escalate_from"
    assert asked == [SMALL]

    status, second = await g.chat(model="careful", tools=[TOOL], gateway=decision)
    assert (status, asked) == (200, [SMALL, LARGE])
    assert _reasons(second) == (["cascade", "escalated_by_caller"], 1)
    assert g.events[-1].escalated_from == first["gateway"]["decision_id"]

    for used in (first, second):  # neither the same one again nor a chain of them
        again = {"escalate_from": used["gateway"]["decision_id"]}
        assert (await g.chat(model="careful", tools=[TOOL], gateway=again))[0] == 400
    assert len(asked) == 2


@pytest.mark.req("MGW-022")
async def test_decisions_are_shared_and_belong_to_one_caller(
    make: Make, engine: AsyncEngine
) -> None:
    url = engine.url.render_as_string(hide_password=False)

    def users(items: Any) -> None:
        items["callers"]["demo-agent"].update(on_behalf_of=True)

    one, two = make(users, database_url=url), make(users, database_url=url)
    for g in (one, two):
        _script(g, small=_says(SMALL, GOOD), large=_says(LARGE, GOOD))

    def of(g: Gateway, user: str, key: str) -> dict[str, str]:
        claims = {"scp": "Models.Access", "oid": user, "tid": "tenant-1"}
        return {**g.headers(**claims), "Idempotency-Key": key}

    async with (
        one.app.router.lifespan_context(one.app),
        two.app.router.lifespan_context(two.app),
    ):
        _, first = await one.chat(of(one, "user-1", "decision-1"), model="careful", tools=[TOOL])
        gateway = {"escalate_from": first["gateway"]["decision_id"]}
        ask = {"model": "careful", "tools": [TOOL], "gateway": gateway}
        assert (await two.chat(of(two, "user-2", "decision-2"), **ask))[0] == 400
        third = await two.chat(of(two, "user-1", "decision-3"), **ask)
        assert third[0] == 200, third
        assert (await one.chat(of(one, "user-1", "decision-4"), **ask))[0] == 400


# --- fallback -------------------------------------------------------------------------------


@pytest.mark.req("MGW-021")
@pytest.mark.parametrize("small", [_down(500), _down(429, **{"retry-after": "5"})])
async def test_no_answer_falls_back_to_the_same_tier_or_above(make: Make, small: Reply) -> None:
    g = make(TWO)
    asked = _script(g, small=small, large=_says(LARGE, content="ok"))
    status, body = await g.chat()
    assert (status, asked) == (200, [SMALL, LARGE])
    assert _reasons(body) == (["static", "fallback"], 2)
    assert [a.why for a in g.events[0].attempts] == ["first", "fallback"]


@pytest.mark.req("MGW-021", "MGW-025")
async def test_an_unknown_cost_stays_unknown_after_a_fallback(make: Make) -> None:
    g = make(TWO)
    _script(g, small=_down(500), large=_says(LARGE, content="ok"))
    await g.chat()
    assert (g.events[0].billed, g.events[0].cost_micro_usd) == ("unknown", None)


@pytest.mark.req("MGW-021")
async def test_a_lower_tier_only_if_the_profile_allows_it(make: Make) -> None:
    changes: dict[str, Any] = {"candidates": [LARGE, SMALL], "limits": {"max_attempts": 2}}
    g = make(_profile(**changes))
    asked = _script(g, large=_down(500))
    status, body = await g.chat()
    assert (status, body["error"]["code"], asked) == (502, "provider_unavailable", [LARGE])
    assert g.events[0].detail["no_fallback"] == ["lower_tier", "tried"]

    g = make(_profile(**changes, allow_downgrade=True))
    asked = _script(g, large=_down(500), small=_says(SMALL, content="ok"))
    status, body = await g.chat()
    assert (status, asked) == (200, [LARGE, SMALL])
    assert _reasons(body) == (["static", "downgrade"], 2)


@pytest.mark.req("MGW-021")
@pytest.mark.parametrize("small", [_down(401), _down(400)])
async def test_a_refused_request_is_not_tried_elsewhere(make: Make, small: Reply) -> None:
    g = make(TWO)
    asked = _script(g, small=small)
    assert (await g.chat())[0] == 502
    assert asked == [SMALL]


@pytest.mark.req("MGW-021")
async def test_attempts_are_bounded(make: Make) -> None:
    g = make(_profile(candidates=[SMALL, LARGE]))  # one attempt
    asked = _script(g, small=_down(500))
    assert (await g.chat())[0] == 502
    assert asked == [SMALL]


@pytest.mark.req("MGW-021")
async def test_a_stream_falls_back_only_before_its_first_piece(make: Make) -> None:
    g = make(TWO)

    def large() -> httpx.Response:
        pieces = [{**p, "model": "fixture-large-1"} for p in TEXT]
        return httpx.Response(200, stream=Lines([*pieces, "[DONE]"]))

    asked = _script(g, small=_down(500), large=large)
    status, events = await _events(g)
    assert (status, events[-1], asked) == (200, "[DONE]", [SMALL, LARGE])
    assert events[-2]["gateway"]["reasons"] == ["static", "fallback"]

    asked = _script(g, small=lambda: httpx.Response(200, stream=Lines(TEXT[:3])))
    _, events = await _events(g)
    assert "error" in events[-1]
    assert asked == [SMALL]


@pytest.mark.req("MGW-021")
async def test_a_slow_attempt_leaves_time_for_the_next(
    make: Make, monkeypatch: pytest.MonkeyPatch
) -> None:
    from modelgw.providers.azure_openai import AzureOpenAI

    g = make(TWO)
    _script(g, large=_says(LARGE, content="ok"))
    real = AzureOpenAI.chat

    async def chat(self: Any, d: Deployment, *rest: Any) -> Any:
        if d.id == SMALL:
            await anyio.sleep(30)
        return await real(self, d, *rest)

    monkeypatch.setattr(AzureOpenAI, "chat", chat)
    registry = g.app.state.service.state.registry
    object.__setattr__(registry.profiles["standard"], "attempt_seconds", 0.05)
    status, body = await g.chat()
    assert (status, _reasons(body)[1]) == (200, 2)
    assert g.events[0].attempts[0].provider_error == "deadline"
    # The whole request is over: nobody else is asked.
    assert (await g.chat(gateway={"deadline_ms": 20}))[0] == 504


# --- rules ----------------------------------------------------------------------------------


def _rules(score: int, **changes: Any) -> Callable[[Any], None]:
    return _profile(candidates=[LARGE, SMALL], mode="rules", min_score=score, **changes)


@pytest.mark.req("MGW-020")
async def test_rules_take_the_cheapest_that_is_good_enough(make: Make) -> None:
    g = make(_rules(0))
    asked = _script(g, small=_says(SMALL, content="ok"), large=_says(LARGE, content="ok"))
    for _ in range(3):  # the same input gives the same choice
        assert (await g.chat())[1]["gateway"]["reasons"] == ["rules"]
    assert asked == [SMALL] * 3
    g = make(_rules(701))
    asked = _script(g, large=_says(LARGE, content="ok"))
    assert (await g.chat())[0] == 200
    assert asked == [LARGE]
    assert g.events[0].refused == {SMALL: ("quality",)}
    g = make(_rules(1000))
    assert (await g.chat())[1]["error"]["reasons"] == ["quality"]


@pytest.mark.req("MGW-020")
async def test_a_model_nobody_measured_is_not_good_enough(make: Make) -> None:
    def edit(items: Any) -> None:
        _rules(0)(items)
        never = {"status": "grandfathered", "reason": "x", "valid_until": "2099-01-01"}
        items["deployments"][SMALL]["evaluation"] = never

    g = make(edit)
    asked = _script(g, large=_says(LARGE, content="ok"))
    await g.chat()
    assert asked == [LARGE]


def test_rules_need_a_score(make: Make) -> None:
    with pytest.raises(ManifestError, match="min_score"):
        make(_profile(mode="rules"))


# --- limits ---------------------------------------------------------------------------------


@pytest.mark.req("MGW-020")
async def test_a_full_quota_means_no_call(make: Make) -> None:
    def edit(items: Any) -> None:
        items["deployments"][SMALL]["quota"] = {"tokens_per_minute": 2000}

    g = make(edit)
    asked = _script(g, small=_says(SMALL, content="ok"))
    assert (await g.chat())[0] == 200  # used 1100, as the provider counted
    status, body = await g.chat()
    assert (status, body["error"]["code"], asked) == (429, "rate_limited", [SMALL])
    assert body["error"]["reasons"] == ["quota"]
    assert (await g.chat(max_completion_tokens=10))[0] == 200


@pytest.mark.req("MGW-020")
async def test_the_circuit_opens_after_failures_and_closes_again(make: Make) -> None:
    g = make(circuit_failures=2, circuit_seconds=0.2)
    asked = _script(g, small=_down(500))
    for _ in range(2):
        assert (await g.chat())[0] == 502
    status, body = await g.chat()
    assert (status, body["error"]["reasons"], len(asked)) == (502, ["circuit_open"], 2)
    await anyio.sleep(0.25)
    asked = _script(g, small=_says(SMALL, content="ok"))
    assert (await g.chat())[0] == 200


@pytest.mark.req("MGW-020")
async def test_the_provider_is_left_alone_as_long_as_it_asks(make: Make) -> None:
    g = make()
    asked = _script(g, small=_down(429, **{"retry-after": "9"}))
    await g.chat()
    resp = await g.http.post(
        "/v1/chat/completions",
        json={"model": "standard", "messages": [{"role": "user", "content": "x"}]},
        headers=g.headers(),
    )
    assert resp.status_code == 502
    assert 1 <= int(resp.headers["retry-after"]) <= 9
    assert asked == [SMALL]


@pytest.mark.req("MGW-020")
async def test_a_caller_has_a_rate_and_a_number_of_requests_at_once(
    make: Make, monkeypatch: pytest.MonkeyPatch
) -> None:
    from modelgw.providers.azure_openai import AzureOpenAI

    def edit(items: Any) -> None:
        limits = {"requests_per_minute": 3, "concurrent": 1}
        items["callers"]["demo-agent"]["limits"] = limits

    g = make(edit)
    working, go = anyio.Event(), anyio.Event()
    real = AzureOpenAI.chat

    async def slow(self: Any, *args: Any) -> Any:
        working.set()
        await go.wait()
        return await real(self, *args)

    monkeypatch.setattr(AzureOpenAI, "chat", slow)
    async with anyio.create_task_group() as tasks:
        tasks.start_soon(g.chat)
        await working.wait()
        assert (await g.chat())[0] == 429
        assert g.events[-1].reason == "caller_concurrency"
        go.set()
    assert [(await g.chat())[0] for _ in range(3)] == [200, 200, 429]
    assert g.events[-1].reason == "caller_rate"
    assert len(g.provider.requests) == 3


def test_a_limit_forgets_after_a_minute(make: Make) -> None:
    now = [100.0]
    limits = Limits(clock=lambda: now[0])
    registry = make().app.state.service.state.registry
    d, caller = registry.deployments[SMALL], registry.callers["demo-agent"]
    limits.begin(d, d.tokens_per_minute)
    assert limits.refusal(d, 1) == ("quota", 60)
    for _ in range(caller.requests_per_minute):
        with limits.slot(caller):
            pass
    now[0] += WINDOW
    assert limits.refusal(d, 1) is None
    with limits.slot(caller):
        pass


# --- the form of an answer --------------------------------------------------------------------


def _choice(*calls: Any, content: str | None = None) -> dict[str, Any]:
    return {"message": {"content": content, **({"tool_calls": list(calls)} if calls else {})}}


ONE = {"type": "function", "function": {"name": "get_payment"}}
OTHER = {**CALL, "function": {"name": "other", "arguments": "{}"}}


@pytest.mark.req("MGW-022")
@pytest.mark.parametrize(
    ("body", "choice", "code"),
    [
        ({}, _choice(content="x"), None),
        ({"tools": [TOOL]}, _choice(GOOD), None),
        ({"tools": [TOOL]}, _choice(OTHER), "tool_not_allowed"),
        ({"tools": [TOOL], "tool_choice": "none"}, _choice(GOOD), "tool_not_allowed"),
        ({"tools": [TOOL], "tool_choice": "required"}, _choice(), "tool_call_missing"),
        ({"tools": [TOOL], "tool_choice": ONE}, _choice(content="x"), "tool_call_missing"),
        (
            {"tools": [TOOL], "parallel_tool_calls": False},
            _choice(GOOD, GOOD),
            "too_many_tool_calls",
        ),
        ({"response_format": SCHEMA}, _choice(content="{}"), None),
        ({"response_format": SCHEMA}, _choice(content="[]"), "text_invalid"),
        ({"response_format": SCHEMA}, _choice(content="{"), "text_invalid"),
    ],
)
def test_the_form_of_an_answer(body: Any, choice: Any, code: str | None) -> None:
    assert problem(body, choice) == code


@pytest.mark.req("MGW-022", "MGW-001")
@pytest.mark.parametrize(
    "schema",
    [
        {"$ref": "https://evil.example/schema.json"},
        {"properties": {"id": {"pattern": "^(a+)+$"}}},
        {"type": "no such type"},
    ],
)
def test_a_schema_cannot_fetch_block_or_break(
    schema: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    import urllib.request

    def never(*_: Any, **__: Any) -> None:
        raise AssertionError("a schema was fetched")

    monkeypatch.setattr(urllib.request, "urlopen", never)
    text = json.dumps({"id": "a" * 60 + "!"})
    body = {
        "response_format": {
            "type": "json_schema",
            "json_schema": {"name": "a", "schema": schema},
        }
    }
    assert problem(body, _choice(content=text)) is None
