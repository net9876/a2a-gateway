# ADR 0001: Terminate A2A with a2a-sdk and serve 1.0 and 0.3 from one endpoint

Date: 2026-12-15. Status: accepted.

## Context

The owner chose to accept A2A 1.0 and 0.3 from the first release. The two versions differ in method names, enum spelling, part shapes and card layout (requirements §2). Writing translators by hand would be large and easy to get wrong.

`a2a-sdk` 1.4.1 already has: a JSON-RPC dispatcher that accepts both versions on one endpoint (`enable_v0_3_compat=True`, version from `A2A-Version`, absent = 0.3); a card serializer that emits 1.0 and 0.3 fields together; a client factory that picks a 0.3 or 1.0 transport from the downstream card. All of them work on the 1.0 protobuf types.

## Decision

The gateway is an A2A server and client built on `a2a-sdk` (`>=1.4,<2`). It implements `RequestHandler` (routing, ownership, audit) and uses `ClientFactory` for downstream calls. Gateway logic sees only 1.0 types.

## Consequences

- Version translation correctness depends on the SDK; the offline test matrix (inbound 1.0/0.3 × downstream 1.0/0.3) guards it, and the SDK version is pinned by the lock file.
- SDK upgrades go through a PR that runs the matrix.
- A protocol feature the SDK lacks waits for the SDK or gets its own ADR.
