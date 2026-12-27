"""Trace context and spans of a chat turn (OBS-001), without any message content.

Every turn has a trace ID, exported or not: it goes to the gateway in ``traceparent``, the
gateway writes it into its audit events, and the chat shows it. Export is on when the standard
``OTEL_EXPORTER_OTLP_ENDPOINT`` is set, as in the gateway (ADR 0005).
"""

from __future__ import annotations

import os
import secrets
from collections.abc import Callable, Iterator
from contextlib import contextmanager

from opentelemetry import context, trace
from opentelemetry.trace import (
    NonRecordingSpan,
    Span,
    SpanContext,
    SpanKind,
    Status,
    StatusCode,
    TraceFlags,
)
from opentelemetry.trace.propagation.tracecontext import TraceContextTextMapPropagator

tracer = trace.get_tracer("chat_orchestrator")
_w3c = TraceContextTextMapPropagator()


def configure() -> Callable[[], None] | None:
    if not os.environ.get("OTEL_EXPORTER_OTLP_ENDPOINT", "").strip():
        return None
    from opentelemetry.exporter.otlp.proto.http.trace_exporter import OTLPSpanExporter
    from opentelemetry.sdk.resources import Resource
    from opentelemetry.sdk.trace import TracerProvider
    from opentelemetry.sdk.trace.export import BatchSpanProcessor

    provider = TracerProvider(resource=Resource.create())
    provider.add_span_processor(BatchSpanProcessor(OTLPSpanExporter()))
    trace.set_tracer_provider(provider)
    return provider.shutdown


@contextmanager
def turn() -> Iterator[tuple[Span, str]]:
    """The root span of a turn and its trace ID."""
    span = tracer.start_span("chat.turn", context=context.Context(), kind=SpanKind.SERVER)
    if not span.get_span_context().is_valid:  # no exporter: still a trace ID to correlate by
        span = NonRecordingSpan(
            SpanContext(
                trace_id=secrets.randbits(128) or 1,
                span_id=secrets.randbits(64) or 1,
                is_remote=False,
                trace_flags=TraceFlags(0),
            )
        )
    token = context.attach(trace.set_span_in_context(span))
    try:
        yield span, format(span.get_span_context().trace_id, "032x")
    finally:
        span.end()
        context.detach(token)


@contextmanager
def step(name: str, **attributes: str) -> Iterator[None]:
    with tracer.start_as_current_span(
        f"chat.{name}",
        kind=SpanKind.CLIENT,
        attributes={f"chat.{k}": v for k, v in attributes.items()},
        record_exception=False,  # an exception's text may quote content
        set_status_on_exception=False,
    ) as span:
        try:
            yield
        except Exception as exc:
            span.set_status(Status(StatusCode.ERROR, type(exc).__name__))
            raise


def headers() -> dict[str, str]:
    carrier: dict[str, str] = {}
    _w3c.inject(carrier)
    return {k: v for k, v in carrier.items() if k in ("traceparent", "tracestate")}
