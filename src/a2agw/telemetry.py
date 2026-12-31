"""OpenTelemetry export over OTLP (OBS-001, ADR 0005). Ported from MCP Gateway
``telemetry.py`` (its ADR 0013), so both gateways report to the same backend the same way.

The backend is chosen only by the standard ``OTEL_*`` environment variables:
``OTEL_EXPORTER_OTLP_ENDPOINT`` (or the per-signal ``..._TRACES_ENDPOINT`` /
``..._METRICS_ENDPOINT``), ``OTEL_EXPORTER_OTLP_HEADERS``, ``OTEL_SERVICE_NAME``,
``OTEL_RESOURCE_ATTRIBUTES``, ``OTEL_TRACES_SAMPLER``. Without an endpoint nothing is
configured and the API stays a no-op, so tests and local runs export nothing.

The headers carry the backend credential: they are read by the exporter from the
environment and never logged here.
"""

from __future__ import annotations

import logging
import os
from collections.abc import Callable, Mapping

from opentelemetry import metrics, trace

log = logging.getLogger(__name__)

SERVICE_NAME = "a2agw"
SERVICE_VERSION = "0.1.0"
# Seconds. Covers sub-millisecond policy checks up to the longest tool timeouts.
DURATION_BUCKETS = (
    0.001, 0.0025, 0.005, 0.01, 0.025, 0.05, 0.075, 0.1, 0.25, 0.5, 0.75,
    1.0, 2.5, 5.0, 10.0, 30.0, 60.0, 120.0, 300.0,
)  # fmt: skip

_ENDPOINT_VARS = (
    "OTEL_EXPORTER_OTLP_ENDPOINT",
    "OTEL_EXPORTER_OTLP_TRACES_ENDPOINT",
    "OTEL_EXPORTER_OTLP_METRICS_ENDPOINT",
)

Shutdown = Callable[[], None]
_shutdown: Shutdown | None = None


def enabled(env: Mapping[str, str] | None = None) -> bool:
    env = os.environ if env is None else env
    if env.get("OTEL_SDK_DISABLED", "").strip().lower() == "true":
        return False
    return any(env.get(name, "").strip() for name in _ENDPOINT_VARS)


def configure(
    env: Mapping[str, str] | None = None, *, service: str = SERVICE_NAME
) -> Shutdown | None:
    """Install the SDK with OTLP/HTTP exporters once per process.

    Returns a function that flushes and stops the exporters, or None when export is off.
    Calling it again returns the same function.
    """
    global _shutdown
    if _shutdown is not None:
        return _shutdown
    env = os.environ if env is None else env
    if not enabled(env):
        return None

    from opentelemetry.exporter.otlp.proto.http.metric_exporter import OTLPMetricExporter
    from opentelemetry.exporter.otlp.proto.http.trace_exporter import OTLPSpanExporter
    from opentelemetry.sdk.metrics import Histogram, MeterProvider
    from opentelemetry.sdk.metrics.export import PeriodicExportingMetricReader
    from opentelemetry.sdk.metrics.view import ExplicitBucketHistogramAggregation, View
    from opentelemetry.sdk.resources import Resource
    from opentelemetry.sdk.trace import TracerProvider
    from opentelemetry.sdk.trace.export import BatchSpanProcessor

    attributes: dict[str, str] = {"service.version": SERVICE_VERSION}
    if not env.get("OTEL_SERVICE_NAME", "").strip():
        attributes["service.name"] = service
    resource = Resource.create(attributes)  # adds OTEL_SERVICE_NAME / OTEL_RESOURCE_ATTRIBUTES

    tracer_provider = TracerProvider(resource=resource)  # sampler from OTEL_TRACES_SAMPLER
    tracer_provider.add_span_processor(BatchSpanProcessor(OTLPSpanExporter()))
    meter_provider = MeterProvider(
        resource=resource,
        metric_readers=[PeriodicExportingMetricReader(OTLPMetricExporter())],
        views=[
            View(
                instrument_type=Histogram,
                aggregation=ExplicitBucketHistogramAggregation(DURATION_BUCKETS),
            )
        ],
    )
    trace.set_tracer_provider(tracer_provider)
    metrics.set_meter_provider(meter_provider)
    log.info("OpenTelemetry export on (OTLP/HTTP)")

    def shutdown() -> None:
        tracer_provider.shutdown()
        meter_provider.shutdown()

    _shutdown = shutdown
    return shutdown
