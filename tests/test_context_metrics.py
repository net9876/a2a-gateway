"""Measurements around every model call: sizes and names only (CTX-007, IDN-004)."""

from __future__ import annotations

import json
import sys
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from opentelemetry.sdk.metrics import MeterProvider
from opentelemetry.sdk.metrics.export import InMemoryMetricReader
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import SimpleSpanProcessor
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "agents"))
from agent_context import ContextOverflow, Item, calls, export, load_policy, model_call  # noqa: E402

pytestmark = pytest.mark.req("CTX-007", "IDN-004")
MARKER = "private text of PAY-1042"
LABELS = {"policy", "section", "result", "type", "outcome"}


class Measured:
    def __init__(self, monkeypatch: pytest.MonkeyPatch) -> None:
        self._spans, self._reader = InMemorySpanExporter(), InMemoryMetricReader()
        provider = TracerProvider()
        provider.add_span_processor(SimpleSpanProcessor(self._spans))
        meter = MeterProvider(metric_readers=[self._reader]).get_meter("test")
        monkeypatch.setattr(calls, "tracer", provider.get_tracer("test"))
        monkeypatch.setattr(calls, "instruments", calls.Instruments(meter))

    def span(self) -> Any:
        [span] = self._spans.get_finished_spans()
        return span

    def points(self) -> dict[str, list[Any]]:
        data = self._reader.get_metrics_data()
        if data is None:
            return {}
        return {
            m.name: list(m.data.data_points)
            for r in data.resource_metrics
            for s in r.scope_metrics
            for m in s.metrics
        }

    def everything(self) -> str:
        span = self.span()
        points = [(n, dict(p.attributes)) for n, ps in self.points().items() for p in ps]
        return json.dumps(
            [dict(span.attributes), span.status.description, len(span.events), points]
        )


@pytest.fixture
def measured(monkeypatch: pytest.MonkeyPatch) -> Measured:
    return Measured(monkeypatch)


def item(section: str, text: str, **kw: Any) -> Item:
    return Item(section, ({"role": "user", "content": text},), **kw)


async def test_a_call_is_measured_without_content(measured: Measured) -> None:
    items = [
        item("history", MARKER + "x" * 60_000),
        item("history", MARKER),
        item("request", MARKER, required=True),
    ]
    async with model_call(load_policy("chat"), items) as call:
        call.answered(
            SimpleNamespace(usage=SimpleNamespace(prompt_tokens=900, completion_tokens=40))
        )
    attributes = measured.span().attributes
    assert attributes["context.policy"] == "chat@2" and attributes["context.omitted"] == 1
    assert (attributes["model.tokens.input"], attributes["model.tokens.output"]) == (900, 40)
    points = measured.points()
    sections = {p.attributes["section"] for p in points["agent.context.section.size"]}
    assert sections == {"history", "request", "note"}
    assert {p.attributes["type"]: p.sum for p in points["agent.model.token.usage"]} == {
        "input": 900,
        "output": 40,
    }
    assert 0 < points["agent.context.utilization"][0].max < 1
    assert {k for ps in points.values() for p in ps for k in p.attributes} <= LABELS
    assert MARKER not in measured.everything()


async def test_an_overflow_is_counted_and_nothing_is_sent(measured: Measured) -> None:
    sent = False
    with pytest.raises(ContextOverflow):
        async with model_call(
            load_policy("chat"), [item("request", MARKER + "x" * 60_000, required=True)]
        ):
            sent = True
    assert not sent
    [point] = measured.points()["agent.context.overflows"]
    assert (point.value, dict(point.attributes)) == (1, {"policy": "chat", "section": "request"})
    assert "agent.model.call.duration" not in measured.points()
    assert MARKER not in measured.everything()


async def test_a_failed_call_names_the_error_type_only(measured: Measured) -> None:
    with pytest.raises(ValueError):
        async with model_call(load_policy("chat"), [item("request", "x", required=True)]):
            raise ValueError(MARKER)
    [point] = measured.points()["agent.model.call.duration"]
    assert point.attributes["outcome"] == "error"
    assert measured.span().status.description == "ValueError"
    assert MARKER not in measured.everything()


def test_export_is_off_without_an_endpoint(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("OTEL_EXPORTER_OTLP_ENDPOINT", raising=False)
    assert export.configure() is None
