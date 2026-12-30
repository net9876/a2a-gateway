"""Spans and metrics, all made from the audit event when a request ends (OBS-001, MGW-004).

One source, so that a trace, a graph and an audit line cannot disagree. Only names from the
registry, codes and numbers get here; users, tasks, grants and IDs stay in the audit. The export is
that of the A2A Gateway: nothing without an ``OTEL_EXPORTER_OTLP_ENDPOINT`` (ADR 0005).
"""

from __future__ import annotations

from collections.abc import Mapping

from opentelemetry import metrics, trace
from opentelemetry.metrics import Meter
from opentelemetry.trace import SpanKind, Status, StatusCode
from opentelemetry.trace.propagation.tracecontext import TraceContextTextMapPropagator

from modelgw.audit import ModelEvent

NONE = "none"


class Instruments:
    def __init__(self, meter: Meter) -> None:
        self.duration = meter.create_histogram(
            "modelgw.request.duration", "s", "A request, from its arrival to its last byte."
        )
        self.first_piece = meter.create_histogram(
            "modelgw.request.first_piece", "s", "Until the first piece of a streamed answer."
        )
        self.attempts = meter.create_counter(
            "modelgw.attempts", "{attempt}", "Calls to a provider, by reason and result."
        )
        self.attempt_duration = meter.create_histogram(
            "modelgw.attempt.duration", "s", "One call to a provider."
        )
        self.tokens = meter.create_counter(
            "modelgw.tokens", "{token}", "Tokens the provider reported."
        )
        self.cost = meter.create_counter(
            "modelgw.cost", "{micro_usd}", "Known cost at the registered price, in micro-USD."
        )


instruments = Instruments(metrics.get_meter("modelgw"))
tracer = trace.get_tracer("modelgw")
_w3c = TraceContextTextMapPropagator()


def _ns(ms: float) -> int:
    return int(ms * 1_000_000)


def record(event: ModelEvent, headers: Mapping[str, str], ended_ns: int) -> None:
    """``headers``: only W3C trace context is read. Sets the event's trace ID if it had none."""
    parent = _w3c.extract({k: headers[k] for k in ("traceparent", "tracestate") if k in headers})
    total = event.duration_ms or 0.0
    began = ended_ns - _ns(total)
    profile = event.profile or NONE
    # Without a profile the request was refused early: its reason is a code of this service.
    labels = {"profile": profile, "decision": event.decision}
    span = tracer.start_span(
        "modelgw.request",
        context=parent,
        kind=SpanKind.SERVER,
        start_time=began,
        attributes={
            "modelgw.operation": event.event,
            "modelgw.profile": profile,
            "modelgw.decision": event.decision,
            "modelgw.reason": event.reason,
            **({"modelgw.caller": event.caller} if event.caller else {}),
            **({"modelgw.purpose": event.purpose} if event.purpose else {}),
            **({"modelgw.profile_version": v} if (v := event.profile_version) else {}),
            **({"modelgw.policy_version": v} if (v := event.policy_version) else {}),
        },
    )
    if event.decision == "error":
        span.set_status(Status(StatusCode.ERROR, event.reason))
    inside = trace.set_span_in_context(span)
    for a in event.attempts:
        result = a.provider_error or a.check or "ok"
        start = began + _ns(a.after_ms or 0.0)
        child = tracer.start_span(
            "modelgw.attempt",
            context=inside,
            kind=SpanKind.CLIENT,
            start_time=start,
            attributes={
                "modelgw.why": a.why,
                "modelgw.deployment": a.deployment,
                "modelgw.model": a.model,
                "modelgw.price": f"{a.price}@{a.price_version}",
                "modelgw.result": result,
                "modelgw.billed": a.billed,
                **{f"modelgw.tokens.{k}": n for k, n in (a.usage or {}).items()},
                **({"modelgw.cost_micro_usd": c} if (c := a.cost_micro_usd) is not None else {}),
            },
        )
        if a.provider_error:
            child.set_status(Status(StatusCode.ERROR, a.provider_error))
        child.end(start + _ns(a.duration_ms or 0.0))
        by = {"profile": profile, "deployment": a.deployment}
        instruments.attempts.add(1, {**by, "why": a.why, "result": result, "billed": a.billed})
        if a.duration_ms is not None:
            instruments.attempt_duration.record(a.duration_ms / 1000, {**by, "result": result})
        for kind, tokens in (a.usage or {}).items():
            instruments.tokens.add(tokens, {**by, "type": kind})
        if a.cost_micro_usd:
            instruments.cost.add(a.cost_micro_usd, by)
    span.end(ended_ns)
    instruments.duration.record(total / 1000, {**labels, "reason": event.reason})
    if event.first_piece_ms is not None:
        instruments.first_piece.record(event.first_piece_ms / 1000, {"profile": profile})
    context = span.get_span_context()
    if event.trace_id is None and context.is_valid:
        event.trace_id = trace.format_trace_id(context.trace_id)
