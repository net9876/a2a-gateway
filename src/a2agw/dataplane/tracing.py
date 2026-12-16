"""Trace spans and W3C trace context (OBS-001, ADR 0005).

- One SERVER span per agent request (``a2agw.request``), continuing the caller's
  ``traceparent`` when it sends one.
- One CLIENT span per downstream call (``a2agw.downstream``), whose context goes to the agent
  in ``traceparent`` / ``tracestate``. Only W3C trace context is read and sent: the caller's
  ``baggage`` is never passed on (SEC-001).
- The audit event of a call records the trace ID, so a trace and an audit line can be joined.

Spans carry only bounded labels (alias, method, outcome, status). Never message content,
tokens, task IDs or caller and user identities: those stay in the audit log. Without an
SDK (no OTLP endpoint, see :mod:`a2agw.telemetry`) the API is a no-op, but an incoming trace
context still flows through to the agent and the audit event.
"""

from __future__ import annotations

from collections.abc import Mapping

from opentelemetry import context, trace
from opentelemetry.context import Context
from opentelemetry.trace import Span, SpanKind, Status, StatusCode
from opentelemetry.trace.propagation.tracecontext import TraceContextTextMapPropagator

TRACE_KEYS = ("traceparent", "tracestate")

tracer = trace.get_tracer("a2agw")
_w3c = TraceContextTextMapPropagator()


def _parent(headers: Mapping[str, str]) -> Context | None:
    carrier = {k: headers[k] for k in TRACE_KEYS if k in headers}
    if "traceparent" not in carrier:
        return None
    parent = _w3c.extract(carrier)
    return parent if trace.get_current_span(parent).get_span_context().is_valid else None


def start_request(headers: Mapping[str, str], alias: str) -> tuple[Span, object]:
    """Start the request span as current; returns it and the token for :func:`end_request`.
    ``headers`` must have lower-case names (Starlette's are)."""
    span = tracer.start_span(
        "a2agw.request",
        context=_parent(headers),
        kind=SpanKind.SERVER,
        attributes={"a2agw.alias": alias},
    )
    token = context.attach(trace.set_span_in_context(span))
    return span, token


def end_request(span: Span, token: object, status: int) -> None:
    span.set_attribute("http.response.status_code", status)
    if status >= 500:
        span.set_status(Status(StatusCode.ERROR))
    span.end()
    context.detach(token)  # pyright: ignore[reportArgumentType]


def annotate(**attributes: str | int) -> None:
    """Add bounded labels to the current request span."""
    span = trace.get_current_span()
    if span.is_recording():
        span.set_attributes({f"a2agw.{k}": v for k, v in attributes.items()})


def start_downstream(alias: str, method: str) -> tuple[Span, dict[str, str]]:
    """A CLIENT span for one downstream call and the headers that carry it to the agent.
    The caller ends the span (:func:`end_downstream`)."""
    span = tracer.start_span(
        "a2agw.downstream",
        kind=SpanKind.CLIENT,
        attributes={"a2agw.alias": alias, "a2agw.method": method},
    )
    carrier: dict[str, str] = {}
    _w3c.inject(carrier, context=trace.set_span_in_context(span))
    return span, carrier


def end_downstream(span: Span, outcome: str) -> None:
    span.set_attribute("a2agw.outcome", outcome)
    if outcome not in ("ok", "client_disconnected", "task_not_found"):
        span.set_status(Status(StatusCode.ERROR))
    span.end()


def current_trace_id() -> str | None:
    """The current trace ID as 32 hex digits, for the audit event."""
    span_context = trace.get_current_span().get_span_context()
    return format(span_context.trace_id, "032x") if span_context.is_valid else None
