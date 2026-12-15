# ADR 0005: OpenTelemetry

Date: 2026-12-15. Status: accepted (within the M3 scope the owner approved).
Requirement: OBS-001. Pattern: MCP Gateway ADR 0013 (OTLP to Grafana Cloud); `telemetry.py`
is ported from there.

## Decision

1. **Export only through the standard `OTEL_*` variables.**
   - `OTEL_EXPORTER_OTLP_ENDPOINT` and `OTEL_EXPORTER_OTLP_HEADERS` turn export on.
   - Without an endpoint nothing is installed and the API is a no-op, so tests and local runs
     export nothing.
   - The credential header is read by the exporter from the environment and never logged.
2. **The gateway makes its own spans:**
   - `a2agw.request` (SERVER) for each call to `/agents/<alias>`, card included. It continues
     the caller's `traceparent` and ends when the response has been sent, so a stream is
     measured to its end.
   - `a2agw.downstream` (CLIENT) for each handled A2A method. Its context goes to the agent in
     `traceparent` / `tracestate`, so traces join with the agent's and with MCP Gateway's.
3. **Only W3C trace context crosses the gateway.**
   - The caller's `baggage` is never passed on (SEC-001).
   - Spans carry only bounded labels: alias, method, outcome and HTTP status.
   - Spans never carry message content, tokens, task IDs or caller and user identities. These
     stay in the audit log, which now records `trace_id` on every event, so the two can be
     joined.
4. **The a2a-sdk's own legacy tracing is off by default.** The gateway sets
   `OTEL_INSTRUMENTATION_A2A_SDK_ENABLED=false` before the SDK is imported, unless the
   operator set it.
   - It wraps dozens of SDK internals per call.
   - Its attribute extractors are not under the gateway's control.

## Consequences

- No metrics yet: latency histograms and a dashboard come with the Azure lab (M4), as in
  MCP Gateway.
- With export off, an incoming trace still flows to the agent and to the audit `trace_id`.
