"""OpenTelemetry spans and W3C trace context to the agent (OBS-001)."""

from __future__ import annotations

from typing import Any

import pytest
from opentelemetry import trace
from opentelemetry.sdk.trace import ReadableSpan, TracerProvider
from opentelemetry.sdk.trace.export import SimpleSpanProcessor
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter
from opentelemetry.trace import SpanContext, SpanKind

from a2agw import telemetry
from tests.conftest import msg_v10

pytestmark = pytest.mark.req("OBS-001")

TRACE_ID = "4bf92f3577b34da6a3ce929d0e0e4736"
CALLER_SPAN = "00f067aa0ba902b7"
TRACEPARENT = f"00-{TRACE_ID}-{CALLER_SPAN}-01"
ALLOWED_ATTRIBUTES = {
    "a2agw.alias",
    "a2agw.method",
    "a2agw.outcome",
    "http.response.status_code",
}


@pytest.fixture(scope="module")
def exporter() -> InMemorySpanExporter:
    exp = InMemorySpanExporter()
    provider = TracerProvider()
    provider.add_span_processor(SimpleSpanProcessor(exp))
    trace.set_tracer_provider(provider)
    return exp


@pytest.fixture
def spans(exporter: InMemorySpanExporter) -> InMemorySpanExporter:
    exporter.clear()
    return exporter


def by_name(exp: InMemorySpanExporter, name: str) -> list[ReadableSpan]:
    return [s for s in exp.get_finished_spans() if s.name == name]


def ctx(span: ReadableSpan) -> SpanContext:
    assert span.context is not None
    return span.context


def last_traceparent(h: Any, alias: str = "echo") -> str:
    posts = [r for r in h.agents[alias].requests if "traceparent" in r]
    assert posts, "the agent got no traceparent"
    return posts[-1]["traceparent"]


async def send(h: Any, extra: dict[str, str] | None = None) -> Any:
    return await h.gw.post(
        "/agents/echo",
        json={"jsonrpc": "2.0", "id": "1", "method": "SendMessage", "params": msg_v10("hi")},
        headers={**h.headers(), **(extra or {})},
    )


async def test_caller_trace_continues_to_the_agent(harness: Any, spans: Any) -> None:
    h = await harness()
    resp = await send(h, {"traceparent": TRACEPARENT})
    assert resp.status_code == 200
    (request,) = by_name(spans, "a2agw.request")
    (downstream,) = by_name(spans, "a2agw.downstream")
    assert format(ctx(request).trace_id, "032x") == TRACE_ID
    assert request.parent is not None and format(request.parent.span_id, "016x") == CALLER_SPAN
    assert request.kind == SpanKind.SERVER and downstream.kind == SpanKind.CLIENT
    assert downstream.parent is not None and downstream.parent.span_id == ctx(request).span_id
    # The agent's parent is the gateway's CLIENT span, in the caller's trace.
    _, trace_id, parent, _ = last_traceparent(h).split("-")
    assert (trace_id, parent) == (TRACE_ID, format(ctx(downstream).span_id, "016x"))
    call = [e for e in h.audit.events if e.event == "a2a.call"][-1]
    assert call.trace_id == TRACE_ID


async def test_new_trace_without_traceparent(harness: Any, spans: Any) -> None:
    h = await harness()
    assert (await send(h)).status_code == 200
    (request,) = by_name(spans, "a2agw.request")
    assert request.parent is None
    trace_id = format(ctx(request).trace_id, "032x")
    assert last_traceparent(h).split("-")[1] == trace_id
    assert [e for e in h.audit.events if e.event == "a2a.call"][-1].trace_id == trace_id


async def test_baggage_is_not_passed_on(harness: Any, spans: Any) -> None:
    h = await harness()
    await send(h, {"traceparent": TRACEPARENT, "baggage": "user=alice", "tracestate": "x=1"})
    last = [r for r in h.agents["echo"].requests if "traceparent" in r][-1]
    assert "baggage" not in last


async def test_spans_carry_only_bounded_labels(harness: Any, spans: Any) -> None:
    h = await harness()
    await send(h, {"traceparent": TRACEPARENT})
    for span in spans.get_finished_spans():
        assert set(span.attributes or {}) <= ALLOWED_ATTRIBUTES, span.attributes
    (request,) = by_name(spans, "a2agw.request")
    (downstream,) = by_name(spans, "a2agw.downstream")
    assert request.attributes == {
        "a2agw.alias": "echo",
        "a2agw.method": "SendMessage",
        "http.response.status_code": 200,
    }
    assert downstream.attributes == {
        "a2agw.alias": "echo",
        "a2agw.method": "SendMessage",
        "a2agw.outcome": "ok",
    }


async def test_stream_span_ends_after_the_stream(harness: Any, spans: Any) -> None:
    h = await harness()
    events = await h.stream("echo", "SendStreamingMessage", msg_v10("hi"))
    assert "result" in events[-1]
    (request,) = by_name(spans, "a2agw.request")
    (downstream,) = by_name(spans, "a2agw.downstream")
    assert downstream.attributes is not None and downstream.attributes["a2agw.outcome"] == "ok"
    assert request.end_time is not None and downstream.end_time is not None
    assert request.end_time >= downstream.end_time
    assert "traceparent" in [r for r in h.agents["echo"].requests if "accept" in r][-1]


async def test_denied_request_is_traced_and_audited(harness: Any, spans: Any) -> None:
    h = await harness()
    resp = await h.gw.post(
        "/agents/echo",
        json={"jsonrpc": "2.0", "id": "1", "method": "SendMessage", "params": msg_v10("hi")},
        headers={**h.headers("caller-c"), "traceparent": TRACEPARENT},
    )
    assert resp.status_code == 404
    (request,) = by_name(spans, "a2agw.request")
    assert request.attributes is not None
    assert request.attributes["http.response.status_code"] == 404
    assert h.audit.events[-1].trace_id == TRACE_ID
    assert not by_name(spans, "a2agw.downstream")


def test_export_is_off_without_an_endpoint() -> None:
    assert telemetry.enabled({}) is False
    assert telemetry.enabled({"OTEL_EXPORTER_OTLP_ENDPOINT": "http://collector:4318"}) is True
    assert (
        telemetry.enabled(
            {"OTEL_EXPORTER_OTLP_ENDPOINT": "http://collector:4318", "OTEL_SDK_DISABLED": "true"}
        )
        is False
    )


def test_sdk_legacy_tracing_is_off_by_default() -> None:
    import os

    assert os.environ.get("OTEL_INSTRUMENTATION_A2A_SDK_ENABLED") == "false"
