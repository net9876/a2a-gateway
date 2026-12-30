# A2A Gateway: Architecture

| Field | Value |
| --- | --- |
| Version | 0.1.0 (2026-12-15) |
| Requirements | `docs/requirements.md` |

## 1. Context

```
Caller (orchestrator / agent)
   │  A2A 1.0 or 0.3 over JSON-RPC, or 1.0 over HTTP+JSON; Entra bearer token
   ▼
A2A Gateway ── registry (manifests, card pins) ── policy (allow-list → OPA)
   │            ownership store (tasks, contexts) ── audit ── OTel
   │  A2A 1.0 or 0.3 (from the downstream card), gateway's own credential
   ▼
Downstream agent ──(MCP client)──► MCP Gateway ──► MCP servers
```

A2A Gateway and MCP Gateway are separate enforcement planes. They share the identity provider, the policy style (default deny, fail closed), the audit format and the trace context; neither trusts the other's decision for its own resources (article §"Separate planes").

## 2. Request path

One Starlette application. The A2A wire handling is `a2a-sdk`'s; the gateway supplies the `RequestHandler` and the context builder.

```
POST /agents/{alias}
 1. AuthenticationMiddleware   → Principal (IDN-001/002) or 401
 2. AgentAccessMiddleware      → resolve alias in registry, check state and pin, allow-list
                                 (REG-002/003, AUZ-001); unknown or denied → 404
 3. a2a-sdk JsonRpcDispatcher  → parses 1.0 or 0.3 (enable_v0_3_compat), validates params
 4. GatewayContextBuilder      → ServerCallContext(user=GatewayUser(principal), state={alias, request_id})
 5. RoutingRequestHandler      → ownership checks (TSK-002/003), downstream call, ownership records,
                                 audit event (AUD-001)
 6. DownstreamPool             → one a2a-sdk Client per alias, built from the pinned card with the
                                 manifest URL (SEC-002) and the agent's credential (IDN-003)
```

The dispatcher returns the result in the inbound version's wire shape; the client sends the request in the downstream version's shape. The handler works only with the 1.0 protobuf types, so every inbound × outbound combination goes through the same code (ADR 0001).

## 3. Components

| Module | Responsibility |
| --- | --- |
| `a2agw.config` | Settings from environment (`A2AGW_*`), pydantic-settings. |
| `a2agw.registry` | Manifest loading and schema validation, card fetch, JCS pin check, gateway card rewrite. |
| `a2agw.identity` | Entra JWT validation (ported from MCP Gateway `identity/tokens.py`), Starlette authentication backend, `Principal`. |
| `a2agw.policy` | `AccessPolicy` port; `AllowListPolicy` (M1), OPA client (M2). |
| `a2agw.tasks` | `OwnershipStore` port; in-memory implementation (M1). |
| `a2agw.dataplane` | Routing request handler, downstream client pool, card and listing endpoints, background card checks (`revalidate`). |
| `a2agw.audit` | Audit event model and JSON-lines sink. |
| `a2agw.grants` | Signed approvals, child grants and decisions; the check before a protected agent (ADR 0009). |
| `a2agw.app` | Application factory and `a2agw` CLI. |

## 4. Key design decisions

- **D1. Per-alias endpoints, not a single router endpoint.** Each agent appears at `/agents/{alias}` with its own card. Standard A2A clients work unchanged (they resolve a card and call its interface URL). Routing by message content was rejected: content is not an authorization input (AUZ-004).
- **D2. The gateway terminates A2A.** It is an A2A server to callers and an A2A client to agents, not a byte-level proxy. This is what makes version translation, ownership checks and audit possible. Cost: task IDs are the downstream's; the gateway does not rewrite them but records their owner.
- **D3. Ownership by deny-as-not-found.** Requests for tasks or contexts the caller does not own fail with `TaskNotFoundError` before any downstream call, so IDs cannot be probed.
- **D4. Card pin = SHA-256 of the JCS-canonical card without `signatures`.** Detects any change in skills, interfaces or security schemes. A changed card needs an owner-approved new pin (REG-006). A manifest may also name the owner's public keys; then the card needs a valid signature too (ADR 0011).
- **D5. Downstream URL from the manifest only.** The downstream card's interface URLs are replaced by the manifest URL before the client is built; a malicious card cannot point the gateway elsewhere (SEC-002).
- **D6. Same auth model as MCP Gateway.** Same token checks and caller kinds, so one Entra setup serves both gateways.
- **D7. Approval in Git, registry in the database** (ADR 0002). A merged pull request to `registry/` is the approval; `manifest apply` loads it into PostgreSQL with audited before/after state. The kill switch and the admin API can only make the gateway stricter or apply what is already merged.
- **D8. Signed delegation chain** (ADR 0003). The gateway sends each downstream call an HMAC-signed `A2A-Gateway-Chain` (root, path, holder); agents pass it back, a caller is bound to the agent it runs, and loops and depth are refused before the call.
- **D9. Traffic control in the shared database** (ADR 0004). Per-caller and per-agent rates and concurrency, a call budget and fan-out limit per delegation root; all-or-nothing admission in PostgreSQL shared by replicas; 429 with `Retry-After`, 503 if the store is down.
- **D10. Own spans, W3C trace context only** (ADR 0005). A SERVER span per request and a CLIENT span per downstream call over OTLP; `traceparent` goes to the agent, `baggage` never does; the audit records `trace_id`. The SDK's legacy tracing is off.
- **D11. Human approval is a signed record of its own** (ADR 0009). For agents with a `protected` manifest section the gateway verifies the approval, the narrowed grants and their binding to the chain before the call, and signs its decision. The executing service verifies again and enforces single use. Without keys such calls are refused.
- **D12. HTTP+JSON is a second door to the same room** (ADR 0010). Its routes run the same authentication, policy, chain, size and traffic checks, then the SDK's REST dispatcher calls the same `RoutingRequestHandler`.
- **D13. Secrets and card numbers stop at the gateway** (ADR 0012). Messages are scanned after the ownership check and before the grant check; responses are scanned event by event. Content is still never an authorization input (AUZ-004).
- **D14. The registry keeps verified cards and checks them in the background** (ADR 0014). `GET /agents` answers from them without calling an agent. A changed card blocks the agent on every replica; an unreachable agent is only retried. Calls still verify the card themselves.
- **D15. A user's identity travels as exchanged tokens plus signed limits** (ADR 0015). Each hop gets a token of its own audience; the service that holds the record decides on the user. No fallback to app-only. Operations: `docs/user-identity.md`.
- **D16. A task across agents runs under a grant tree in the database** (ADR 0016). A reviewed policy says who may start it and what each agent on the path may do. Every hop gets less than the one before; the signed tokens only point into the tree. MCP Gateway asks before each tool call, so revocation and the budget hold in both. Operations: `docs/multi-hop.md`.
- **D17. Agents build their own context** (ADR 0017, proposed). A library with a policy file per use selects what a model sees; results of authorized tasks are not reused. The gateway neither builds nor reads prompts. See `docs/context.md`.
- **D18. Agents reach models through a Model Gateway** (ADR 0018 to 0020, proposed, not built). A separate service with its own identity and database. Agents ask for a profile; approved manifests and rules choose the deployment. See `docs/model-gateway.md`.

## 5. Deployment (M4, ADR 0006)

Azure Container Apps in MCP Gateway's lab environment (MiniBank resource group), read through Terraform data sources: the gateway (external ingress) and two echo fixture agents (internal). Its own database on the shared Entra-only PostgreSQL server, its own identity and Key Vault (chain key, later downstream credentials), images by digest from the shared registry, OTel to Grafana Cloud when configured. Terraform in `infra/terraform/envs/minibank-lab`, its own state; `scripts/lab-deploy.ps1` creates the infrastructure, and the `deploy-lab` GitHub workflow rolls out cosign-signed images, verified before rollout (M4c, ADR 0006). The payment-hold agent (`agents/payment_hold`, ADR 0007) adds a third internal agent app with its own identity; it reaches its tools through MCP Gateway.

The chat orchestrator (`agents/chat_orchestrator`, ADR 0013) is a caller, not a part of the gateway: a page where a signed-in user asks, and a model that chooses among the agents `GET /agents` returns. It is prepared in the same Terraform and off by default (`chat_enabled`). Sequence, local run and smoke test: `docs/chat-orchestrator.md`.
