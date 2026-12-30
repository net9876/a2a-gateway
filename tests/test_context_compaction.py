"""Summaries checked by code, and one budget connection around every model call."""

from __future__ import annotations

import asyncio
import json
import sys
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "agents"))
from agent_context import (  # noqa: E402
    BudgetExceeded,
    Item,
    Summary,
    build,
    load_policy,
    model_call,
    pinned,
)
from chat_orchestrator.catalog import AgentOption  # noqa: E402
from chat_orchestrator.planner import (  # noqa: E402
    Memo,
    NoAgent,
    Planner,
    PlannerError,
    Said,
    _items,  # pyright: ignore[reportPrivateUsage]
)

AGENTS = {"faq": AgentOption("faq", "FAQ", "Answers questions.")}
CORRECTION = "Correction: never PAY-1030, I only mean PAY-1042."


class Ledger:
    """Only for tests: a limit in tokens per task."""

    enforces = True

    def __init__(self, limit: int = 10**9) -> None:
        self.limit = limit
        self.used: dict[str, int] = {}
        self.open: dict[str, int] = {}
        self.calls = 0

    async def reserve(self, task: str, call: str, tokens: int) -> None:
        if self.used.get(task, 0) + sum(self.open.values()) + tokens > self.limit:
            raise BudgetExceeded("limit")
        self.open[call] = tokens
        self.calls += 1

    async def settle(self, task: str, call: str, used: int | None) -> None:
        reserved = self.open.pop(call)
        self.used[task] = self.used.get(task, 0) + (reserved if used is None else used)


class Model:
    """Answers a request without tools with ``summary``, any other with ``no_agent``."""

    def __init__(self, summary: str | Exception = "The user asks about PAY-1042.") -> None:
        self.summary = summary
        self.summaries: list[str] = []
        self.choices: list[str] = []
        self.chat = SimpleNamespace(completions=SimpleNamespace(create=self._create))

    async def _create(self, **request: Any) -> Any:
        text = json.dumps(request["messages"], ensure_ascii=False)
        if "tools" in request:
            self.choices.append(text)
            function = SimpleNamespace(name="no_agent", arguments='{"message": "None."}')
            call = SimpleNamespace(id="c", type="function", function=function)
            message = SimpleNamespace(content=None, tool_calls=[call])
        else:
            self.summaries.append(text)
            if isinstance(self.summary, Exception):
                raise self.summary
            message = SimpleNamespace(content=self.summary, tool_calls=None)
        usage = SimpleNamespace(prompt_tokens=100, completion_tokens=10)
        return SimpleNamespace(choices=[SimpleNamespace(message=message)], usage=usage)


def planner(model: Model, *, enabled: bool = True, budget: Any = None) -> Planner:
    made = Planner(cast(Any, model), "m", budget)
    policy = made._policy  # pyright: ignore[reportPrivateUsage]
    made._policy = replace(  # pyright: ignore[reportPrivateUsage]
        policy, compaction=replace(policy.compaction, enabled=enabled)
    )
    return made


def talk(turns: int = 20) -> list[Said]:
    out = [Said("user", CORRECTION)]
    for i in range(turns):
        out += [Said("assistant", f"Answer {i}. " + "Policy text. " * 100), Said("user", "Go on")]
    return out


@pytest.mark.req("CTX-008")
async def test_long_history_becomes_a_summary_and_keeps_the_users_words() -> None:
    model, memo = Model(), Memo()
    p, history = planner(model), talk()
    assert await p.decide(history, AGENTS, memo=memo) == NoAgent("None.")
    assert len(model.summaries) == 1 and memo.summary is not None
    [sent] = model.choices
    assert memo.summary.text in sent and CORRECTION in sent
    assert "Answer 0." not in sent and "Answer 19." in sent

    # The next turn uses the same summary: no second paid call while the rest fits.
    await p.decide([*history, Said("assistant", "ok"), Said("user", "And?")], AGENTS, memo=memo)
    assert len(model.summaries) == 1 and memo.summary.text in model.choices[-1]


@pytest.mark.req("CTX-008")
async def test_no_summary_when_switched_off_or_not_needed() -> None:
    model = Model()
    await planner(model, enabled=False).decide(talk(), AGENTS, memo=Memo())
    await planner(model).decide(talk(2), AGENTS, memo=Memo())
    assert model.summaries == [] and len(model.choices) == 2
    assert not load_policy("chat").compaction.enabled


@pytest.mark.req("CTX-008")
@pytest.mark.parametrize(
    "bad",
    ["The user asks about PAY-9999.", "", "word " * 2000, RuntimeError("down")],
    ids=["invented ID", "empty", "too long", "provider error"],
)
async def test_a_bad_summary_is_not_used(bad: str | Exception) -> None:
    model, memo = Model(bad), Memo()
    await planner(model).decide(talk(), AGENTS, memo=memo)
    assert memo.summary is None and len(model.summaries) == 1
    [sent] = model.choices
    assert "PAY-9999" not in sent and CORRECTION in sent


@pytest.mark.req("CTX-008", "AUZ-004")
async def test_a_summary_does_not_make_a_number_something_the_user_wrote() -> None:
    class Eager(Model):
        async def _create(self, **request: Any) -> Any:
            answer = await super()._create(**request)
            if "tools" in request:
                args = {"alias": "faq", "task": "Explain case 777."}
                answer.choices[0].message.tool_calls[0].function = SimpleNamespace(
                    name="delegate", arguments=json.dumps(args)
                )
            return answer

    model = Eager("Case 777 was named.")
    history = talk()
    history[1] = Said("assistant", "Such as 777? " + "x " * 300, facts=False)
    memo = Memo()
    with pytest.raises(PlannerError, match="no_valid_choice"):
        await planner(model).decide(history, AGENTS, memo=memo)
    assert memo.summary is not None  # it was used, and still proves nothing


@pytest.mark.req("CTX-008")
@pytest.mark.parametrize("summarized", [False, True])
def test_a_repeated_id_does_not_push_out_a_limit(summarized: bool) -> None:
    policy = load_policy("chat")
    policy = replace(policy, sections={**policy.sections, "history": 100, "pinned": 100})
    limit = "Answer without amounts."
    said = [Said("user", limit), *[Said("user", "Why is PAY-1042 held?")] * 20]
    summary = Summary("The user asked about PAY-1042.", 15) if summarized else None
    built = build(policy, _items(said, AGENTS, None, policy, summary))
    text = json.dumps(built.messages)
    assert limit in text and text.count("Why is") < 20


@pytest.mark.req("CTX-003")
def test_limits_and_corrections_are_pinned() -> None:
    policy = load_policy("chat")
    for text in ("Don\u2019t release it", "Only the first", "PAY-1042 please", "NEVER do that"):
        assert pinned(policy, text), text
    assert not pinned(policy, "Thank you, go on")


@pytest.mark.req("CTX-006")
async def test_every_call_reserves_and_settles() -> None:
    ledger = Ledger()
    await planner(Model(), budget=ledger).decide(talk(), AGENTS, memo=Memo(), task="t1")
    assert ledger.calls == 2 and ledger.open == {}  # the summary and the choice
    assert ledger.used == {"t1": 220}


@pytest.mark.req("CTX-006")
async def test_nothing_is_sent_without_budget() -> None:
    model = Model()
    with pytest.raises(PlannerError, match="budget_exceeded"):
        await planner(model, budget=Ledger(10)).decide(talk(), AGENTS, memo=Memo(), task="t1")
    assert model.summaries == model.choices == []


@pytest.mark.req("CTX-006")
async def test_a_required_budget_must_be_connected() -> None:
    policy = replace(load_policy("chat"), budget_required=True)
    items = [Item("request", ({"role": "user", "content": "x"},), required=True)]
    for budget, task in ((None, "t1"), (Ledger(), "")):
        with pytest.raises(BudgetExceeded):
            async with model_call(policy, items, budget=budget, task=task):
                raise AssertionError("sent")
    async with model_call(policy, items, budget=Ledger(), task="t1"):
        pass


@pytest.mark.req("CTX-006")
async def test_unknown_use_counts_in_full_also_when_cancelled() -> None:
    ledger = Ledger()
    items = [Item("request", ({"role": "user", "content": "x"},), required=True)]

    async def hang() -> None:
        async with model_call(load_policy("chat"), items, budget=ledger, task="t1"):
            await asyncio.sleep(60)

    job = asyncio.create_task(hang())
    await asyncio.sleep(0.05)
    job.cancel()
    with pytest.raises(asyncio.CancelledError):
        await job
    assert ledger.open == {} and ledger.used["t1"] > load_policy("chat").output_tokens
