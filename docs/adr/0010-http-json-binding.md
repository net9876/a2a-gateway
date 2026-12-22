# ADR 0010: HTTP+JSON binding

Date: 2026-12-22. Status: proposed (accepted when this pull request is merged). Requirements: PROTO-006. Builds on ADR 0001.

## Context

Until M5 the gateway spoke only JSON-RPC. A2A 1.0 also defines an HTTP+JSON binding (`POST /message:send`, `GET /tasks/{id}`, ...), and an agent may offer only that one.

## Decision

1. **Same address.** The paths of the specification are appended to the agent's gateway URL: `/agents/{alias}/message:send`. The gateway card lists JSON-RPC 1.0, JSON-RPC 0.3 and HTTP+JSON 1.0, in that order, so existing clients keep their choice.
2. **Same gates.** Every HTTP+JSON route runs the code JSON-RPC runs: authentication, policy, delegation chain, size limit and traffic limits. Then the SDK's `RestDispatcher` calls the same `RoutingRequestHandler`, which owns the ownership checks, grants and audit. A test calls every route without a token and with a forbidden caller.
3. **Only A2A 1.0.** The 0.3 form of this binding (`/v1/message:send`) is not served. A missing `A2A-Version` header means 0.3, so it is refused with `VERSION_NOT_SUPPORTED`.
4. **Downstream: JSON-RPC first.** An agent is called over JSON-RPC if it offers it, else over HTTP+JSON 1.0, always at the manifest endpoint (SEC-002).
5. **Audit** events carry `binding`: `JSONRPC` or `HTTP+JSON`.

Refusals made before the dispatcher (401, 404, 413, 429, 503) keep the gateway's own short JSON body on both bindings, so unknown and forbidden agents still look the same.

## Consequences

- On HTTP+JSON an A2A error is an HTTP status (a foreign task answers 404), on JSON-RPC it is a 200 with an error object. That is what the specification asks for.
- The gateway card of every agent has one more interface. Pins are not affected: a pin covers the agent's own card.
- gRPC stays out. Container Apps ingress and the fixtures would need separate work, and no agent asks for it.
