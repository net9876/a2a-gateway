"""Traffic control: rates, concurrency, root budgets and fan-out (BUD-001, BUD-002, DLG-002)."""

from __future__ import annotations

import time
from typing import Any

import anyio
import pytest
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from a2agw.dataplane.admission import (
    AdmissionStore,
    AdmissionUnavailable,
    MemoryAdmissionStore,
    Refusal,
    SqlAdmissionStore,
    TrafficLimits,
)
from a2agw.dataplane.admission import Scope as Limit
from a2agw.dataplane.delegation import HEADER, Chain, ChainSigner
from a2agw.dataplane.limits import Rate
from a2agw.store.db import sessionmaker
from tests.conftest import CHAIN_KEY, msg_v10

SIGNER = ChainSigner([CHAIN_KEY])
NO_LIMITS = {
    "caller_rate": "",
    "caller_concurrency": "",
    "agent_rate": "",
    "agent_concurrency": "",
    "root_call_budget": "",
    "root_fanout": "",
}


class Clock:
    def __init__(self) -> None:
        self.now = 1_000_000.0

    def __call__(self) -> float:
        return self.now


@pytest.fixture(params=["memory", "sql"])
async def store(request: pytest.FixtureRequest, sql_engine: Any) -> Any:
    clock = Clock()
    s: AdmissionStore = (
        MemoryAdmissionStore(clock=clock)
        if request.param == "memory"
        else SqlAdmissionStore(sessionmaker(sql_engine), clock=clock)
    )
    return s, clock


# ---- the store ----------------------------------------------------------------------------


@pytest.mark.req("BUD-001")
async def test_rate_refuses_and_refills(store: Any) -> None:
    s, clock = store
    scope = [Limit("caller", ("caller", "a"), rates=(Rate.parse("2/min"),))]
    assert await s.admit(scope) is None
    assert await s.admit(scope) is None
    refusal = await s.admit(scope)
    assert isinstance(refusal, Refusal)
    assert (refusal.kind, refusal.scope, refusal.limit) == ("rate", "caller", "2/min")
    assert 29 <= refusal.retry_after_seconds <= 30
    clock.now += 30
    assert await s.admit(scope) is None


@pytest.mark.req("BUD-001")
async def test_concurrency_leases(store: Any) -> None:
    s, clock = store
    scope = [Limit("agent", ("agent", "echo"), concurrency=1)]
    assert await s.admit(scope, lease_id="l1", lease_ttl=60) is None
    refusal = await s.admit(scope, lease_id="l2", lease_ttl=60)
    assert refusal is not None and refusal.kind == "concurrency"
    await s.release("l1")
    await s.release("l1")  # idempotent
    assert await s.admit(scope, lease_id="l3", lease_ttl=60) is None
    clock.now += 61  # the holder of l3 died: its slot frees itself
    assert await s.admit(scope, lease_id="l4", lease_ttl=60) is None


@pytest.mark.req("BUD-001")
async def test_root_budget_never_refills_until_it_expires(store: Any) -> None:
    s, clock = store
    expires = clock.now + 100
    scope = [Limit("root", ("root", "r1"), budget=2, budget_expires=expires)]
    assert await s.admit(scope) is None
    assert await s.admit(scope) is None
    clock.now += 50
    refusal = await s.admit(scope)
    assert refusal is not None and (refusal.kind, refusal.limit) == ("budget", "2 calls")
    assert refusal.retry_after_seconds == 50
    clock.now += 51  # the root expired; a value with that root is refused anyway (DLG-001)
    assert (
        await s.admit([Limit("root", ("root", "r1"), budget=2, budget_expires=clock.now + 9)])
        is None
    )


@pytest.mark.req("BUD-001")
async def test_all_or_nothing(store: Any) -> None:
    s, _clock = store
    tight = Limit("agent", ("agent", "echo"), rates=(Rate.parse("1/min"),))
    loose = Limit("caller", ("caller", "a"), rates=(Rate.parse("5/min"),))
    assert await s.admit([tight]) is None
    for _ in range(3):
        assert await s.admit([loose, tight]) is not None
    # The refused calls debited nothing from the caller's own rate.
    for _ in range(5):
        assert await s.admit([loose]) is None


@pytest.mark.req("BUD-001")
async def test_prune_removes_expired_budgets_and_leases(sql_engine: Any) -> None:
    clock = Clock()
    s = SqlAdmissionStore(sessionmaker(sql_engine), clock=clock)
    await s.admit([Limit("root", ("root", "old"), budget=5, budget_expires=clock.now + 10)])
    await s.admit([Limit("root", ("root", "new"), budget=5, budget_expires=clock.now + 1000)])
    await s.admit([Limit("agent", ("agent", "x"), concurrency=3)], lease_id="l", lease_ttl=10)
    clock.now += 20
    assert await s.prune() == 2  # the old budget and the stale lease
    assert await s.prune() == 0


def test_scopes() -> None:
    limits = TrafficLimits(
        caller_rate=Rate.parse("1/s"), agent_concurrency=4, root_call_budget=9, root_fanout=2
    )
    root = limits.scopes("agent:a", "echo", "r", 1, 50.0)
    assert [s.kind for s in root] == ["caller", "agent", "root"]
    child = limits.scopes("agent:a", "echo", "r", 2, 50.0)
    assert [s.kind for s in child] == ["caller", "agent", "root", "fanout"]
    assert TrafficLimits().scopes("agent:a", "echo", "r", 3, 50.0) == []


# ---- through the gateway --------------------------------------------------------------------


class SlowPosts:
    def __init__(self, app: ASGIApp, delay: float) -> None:
        self.app = app
        self.delay = delay

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http" or scope["method"] != "POST":
            await self.app(scope, receive, send)
            return

        async def slow_send(message: Message) -> None:
            if message["type"] == "http.response.start":
                await anyio.sleep(self.delay)
            await send(message)

        await self.app(scope, receive, slow_send)


def limits(**overrides: Any) -> dict[str, Any]:
    return {**NO_LIMITS, **overrides}


async def call(
    h: Any, alias: str = "echo", caller: str = "caller-a", chain: str | None = None
) -> Any:
    headers = h.headers(caller)
    if chain is not None:
        headers[HEADER] = chain
    return await h.gw.post(
        f"/agents/{alias}",
        json={"jsonrpc": "2.0", "id": "1", "method": "SendMessage", "params": msg_v10("hi")},
        headers=headers,
    )


def posts(h: Any, alias: str = "echo") -> int:
    return len(
        [
            r
            for r in h.agents[alias].requests
            if r.get("content-type", "").startswith("application/json")
        ]
    )


@pytest.mark.req("BUD-002")
async def test_caller_rate_answers_429_with_retry_after(harness: Any) -> None:
    h = await harness(settings_extra=limits(caller_rate="2/min"))
    assert (await call(h)).status_code == 200
    assert (await call(h)).status_code == 200
    resp = await call(h)
    assert resp.status_code == 429
    assert resp.json() == {"error": "rate_limited", "scope": "caller"}
    assert 1 <= int(resp.headers["retry-after"]) <= 30
    assert posts(h) == 2
    event = h.audit.events[-1]
    assert (event.event, event.decision, event.policy_id, event.reason, event.caller) == (
        "access.limited",
        "deny",
        "a2agw.limit.rate",
        "caller 2/min",
        "caller-a",
    )
    # Another caller has its own counter.
    assert (await call(h, caller="caller-b")).status_code == 200


@pytest.mark.req("BUD-001")
async def test_agent_rate_counts_all_callers(harness: Any) -> None:
    h = await harness(settings_extra=limits(agent_rate="2/min"))
    assert (await call(h, caller="caller-a")).status_code == 200
    assert (await call(h, caller="caller-b")).status_code == 200
    resp = await call(h, caller="caller-a")
    assert (resp.status_code, resp.json()["scope"]) == (429, "agent")
    assert (await call(h, alias="legacy")).status_code == 200


@pytest.mark.req("BUD-001")
async def test_root_call_budget(harness: Any) -> None:
    h = await harness(
        caller_agents={"caller-b": "legacy"}, settings_extra=limits(root_call_budget=2)
    )
    value = SIGNER.encode(Chain("root-b", ("legacy",), time.time() + 60))
    assert (await call(h, caller="caller-b", chain=value)).status_code == 200
    assert (await call(h, caller="caller-b", chain=value)).status_code == 200
    resp = await call(h, caller="caller-b", chain=value)
    assert (resp.status_code, resp.json()) == (429, {"error": "budget_exhausted", "scope": "root"})
    event = h.audit.events[-1]
    assert (event.root_id, event.policy_id) == ("root-b", "a2agw.limit.budget")
    # A new root (no chain) has a budget of its own.
    assert (await call(h, caller="caller-b")).status_code == 200


@pytest.mark.req("DLG-002")
async def test_fan_out_limit_per_root(harness: Any) -> None:
    h = await harness(
        caller_agents={"caller-b": "legacy"},
        settings_extra=limits(root_fanout=1),
        wrap_agent=lambda alias, app: SlowPosts(app, 0.3) if alias == "echo" else app,
    )
    value = SIGNER.encode(Chain("root-f", ("legacy",), time.time() + 60))
    results: list[Any] = []

    async def child() -> None:
        results.append(await call(h, caller="caller-b", chain=value))

    async with anyio.create_task_group() as tg:
        tg.start_soon(child)
        tg.start_soon(child)
    codes = sorted(r.status_code for r in results)
    assert codes == [200, 429]
    refused = next(r for r in results if r.status_code == 429)
    assert refused.json() == {"error": "concurrency_limited", "scope": "fanout"}
    # The slot was released when the first call finished.
    assert (await call(h, caller="caller-b", chain=value)).status_code == 200


@pytest.mark.req("BUD-001")
async def test_stream_holds_its_slot_until_it_ends(harness: Any) -> None:
    h = await harness(settings_extra=limits(caller_concurrency=1))
    events = await h.stream("echo", "SendStreamingMessage", msg_v10("hi"))
    assert "result" in events[-1]
    assert (await call(h)).status_code == 200  # released after the stream
    assert (await call(h)).status_code == 200  # and after a plain call


@pytest.mark.req("BUD-001")
async def test_refused_calls_do_not_reach_the_agent_or_hold_slots(harness: Any) -> None:
    h = await harness(settings_extra=limits(caller_concurrency=1, caller_rate="1/min"))
    assert (await call(h)).status_code == 200
    assert (await call(h)).status_code == 429
    assert posts(h) == 1


@pytest.mark.req("BUD-002")
async def test_store_failure_fails_closed(harness: Any) -> None:
    h = await harness(settings_extra=limits(caller_rate="5/min"))

    class Broken(MemoryAdmissionStore):
        async def admit(self, *args: Any, **kwargs: Any) -> Refusal | None:
            raise AdmissionUnavailable("down")

    h.app.state.gateway.admission = Broken()
    resp = await call(h)
    assert (resp.status_code, resp.json()) == (503, {"error": "admission_unavailable"})
    assert posts(h) == 0
    assert h.audit.events[-1].event == "admission.unavailable"


async def test_limits_can_be_turned_off(harness: Any) -> None:
    h = await harness(settings_extra=NO_LIMITS)
    for _ in range(5):
        assert (await call(h)).status_code == 200


@pytest.mark.req("BUD-001")
async def test_replicas_share_the_database_counters(
    harness: Any, sql_engine: Any, tmp_path: Any
) -> None:
    url = str(sql_engine.url.render_as_string(hide_password=False))
    extra = limits(caller_rate="2/min")
    one = await harness(database_url=url, registry_dir=tmp_path / "r1", settings_extra=extra)
    two = await harness(database_url=url, registry_dir=tmp_path / "r2", settings_extra=extra)
    async with one.app.router.lifespan_context(one.app), two.app.router.lifespan_context(two.app):
        assert (await call(one)).status_code == 200
        assert (await call(two)).status_code == 200
        assert (await call(one)).status_code == 429
        assert (await call(two)).status_code == 429
