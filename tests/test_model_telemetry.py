"""What the Model Gateway reports about a request: names, codes and numbers (MGW-004, OBS-001)."""

from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any

import httpx
import pytest
from opentelemetry.sdk.metrics import MeterProvider
from opentelemetry.sdk.metrics.export import InMemoryMetricReader
from opentelemetry.sdk.trace import ReadableSpan, TracerProvider
from opentelemetry.sdk.trace.export import SimpleSpanProcessor
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter

from modelgw import telemetry
from tests.model_ledger import TestLedger
from tests.test_model_gateway import SECRET, TOOL, Gateway, Make
from tests.test_model_gateway import make as make  # pytest fixture
from tests.test_model_registry_db import engine as engine  # pytest fixture
from tests.test_model_routing import BAD, GOOD, LARGE, SMALL, _down, _profile, _says, _script

pytestmark = pytest.mark.req("MGW-004", "OBS-001")
TRACE_ID = "4bf92f3577b34da6a3ce929d0e0e4736"
PARENT = f"00-{TRACE_ID}-00f067aa0ba902b7-01"
DASHBOARD = Path(__file__).resolve().parents[1] / "observability/grafana/model-gateway.json"


class Measured:
    def __init__(self, patch: pytest.MonkeyPatch) -> None:
        self._spans, self._reader = InMemorySpanExporter(), InMemoryMetricReader()
        provider = TracerProvider()
        provider.add_span_processor(SimpleSpanProcessor(self._spans))
        meter = MeterProvider(metric_readers=[self._reader]).get_meter("test")
        patch.setattr(telemetry, "tracer", provider.get_tracer("test"))
        patch.setattr(telemetry, "instruments", telemetry.Instruments(meter))

    def spans(self) -> tuple[ReadableSpan, list[ReadableSpan]]:
        found = self._spans.get_finished_spans()
        (request,) = [s for s in found if s.name == "modelgw.request"]
        return request, [s for s in found if s.name == "modelgw.attempt"]

    def points(self) -> dict[str, list[tuple[dict[str, Any], Any]]]:
        data = self._reader.get_metrics_data()
        assert data is not None
        return {
            m.name: [
                (dict(p.attributes or {}), getattr(p, "value", None) or getattr(p, "count", None))
                for p in m.data.data_points
            ]
            for r in data.resource_metrics
            for s in r.scope_metrics
            for m in s.metrics
        }

    def everything(self) -> str:
        found = self._spans.get_finished_spans()
        spans = [[s.name, dict(s.attributes or {}), s.status.description] for s in found]
        assert all(not s.events for s in found)
        return json.dumps([spans, self.points()])


@pytest.fixture
def measured(monkeypatch: pytest.MonkeyPatch) -> Measured:
    return Measured(monkeypatch)


async def test_a_step_up_in_the_callers_trace(make: Make, measured: Measured) -> None:
    g: Gateway = make()
    _script(g, small=_says(SMALL, BAD), large=_says(LARGE, GOOD))
    headers = {**g.headers(), "traceparent": PARENT}
    assert (await g.chat(headers, model="careful", tools=[TOOL]))[0] == 200
    request, attempts = measured.spans()
    assert request.context is not None and request.parent is not None
    assert format(request.context.trace_id, "032x") == TRACE_ID == g.events[0].trace_id
    assert [dict(a.attributes or {})["modelgw.why"] for a in attempts] == ["first", "step_up"]
    assert [dict(a.attributes or {})["modelgw.result"] for a in attempts] == [
        "tool_arguments_invalid",
        "ok",
    ]
    first, second = attempts
    assert request.start_time and request.end_time and second.end_time
    assert first.end_time and second.start_time
    assert request.start_time <= first.end_time <= second.start_time + 1_000_000
    assert second.end_time <= request.end_time + 1_000_000
    points = measured.points()
    assert sum(v for _, v in points["modelgw.attempts"]) == 2
    assert sum(v for _, v in points["modelgw.cost"]) == g.events[0].cost_micro_usd


async def test_no_content_identity_or_id_leaves_the_audit(make: Make, measured: Measured) -> None:
    g: Gateway = make()
    options = {"correlation_id": "corr-9999"}
    headers = g.headers()
    await g.chat(headers, gateway=options, tools=[TOOL])
    await g.chat(model="made-up-name-4711", gateway=options)
    await g.chat({**g.headers(), "Authorization": "Bearer wrong-token"})
    g.provider.fail = lambda: httpx.Response(500, text=f"about {SECRET}")
    await g.chat()
    seen = json.dumps(
        [[s.name, dict(s.attributes or {})] for s in measured._spans.get_finished_spans()]  # pyright: ignore[reportPrivateUsage]
    ) + json.dumps(measured.points())
    private = [SECRET, "PAY-1042", "corr-9999", "made-up-name-4711", "wrong-token", "demo-client"]
    private += [headers["Idempotency-Key"], "get_payment", *(e.decision_id for e in g.events)]
    assert [p for p in private if p in seen] == []


async def test_a_fallback_and_an_unknown_cost(make: Make, measured: Measured) -> None:
    g: Gateway = make(_profile(candidates=[SMALL, LARGE], limits={"max_attempts": 2}))
    _script(g, small=_down(500), large=_says(LARGE, GOOD))
    await g.chat(tools=[TOOL])
    found = {(a["why"], a["billed"], a["result"]) for a, _ in measured.points()["modelgw.attempts"]}
    assert ("fallback", "yes", "ok") in found
    assert ("first", "unknown", "unavailable") in found


async def test_a_new_trace_is_named_in_the_audit(make: Make, measured: Measured) -> None:
    g: Gateway = make()
    await g.chat()
    request, _ = measured.spans()
    assert request.context is not None
    assert g.events[0].trace_id == format(request.context.trace_id, "032x")


async def test_measuring_never_costs_an_answer(
    make: Make, engine: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    def broken(*_: Any) -> None:
        raise RuntimeError("no")

    monkeypatch.setattr(telemetry, "record", broken)
    g: Gateway = make(ledger=await TestLedger(engine).open(caller=10**6))
    assert (await g.chat())[0] == 200
    assert len(g.events) == 1


async def test_the_dashboard_asks_only_for_what_exists(make: Make, measured: Measured) -> None:
    g: Gateway = make()
    await g.chat()
    await g.http.post(
        "/v1/chat/completions",
        json={"model": "standard", "messages": [{"role": "user", "content": "x"}], "stream": True},
        headers=g.headers(),
    )
    units = {"modelgw.request.duration": "_seconds", "modelgw.request.first_piece": "_seconds"}
    units["modelgw.attempt.duration"] = "_seconds"
    names = {
        "modelgw.request.duration",
        "modelgw.request.first_piece",
        "modelgw.attempt.duration",
        "modelgw.attempts",
        "modelgw.tokens",
        "modelgw.cost",
    }
    assert set(measured.points()) <= names
    known = {n.replace(".", "_") + units.get(n, "_total") for n in names}
    text = DASHBOARD.read_text(encoding="utf-8")
    asked = set(re.findall(r"modelgw_[a-z_]+", text))
    assert asked
    assert {re.sub(r"_(bucket|count|sum)$", "", a) for a in asked} == known
    labels = {k for points in measured.points().values() for a, _ in points for k in a}
    used = set(re.findall(r"by \(([^)]*)\)", text))
    assert {x.strip() for u in used for x in u.split(",")} <= labels | {"le"}
