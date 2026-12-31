# A2A Gateway: Implementation Brief

| Field | Value |
| --- | --- |
| Version | 0.1.0 (2026-12-15) |
| Authorized | Owner decision 2026-12-15 (Collab decision `01M9WXQPK047YFNPNHNAKA1VV0`): docs, M0 and M1 locally. Azure (M4) needs a separate approval. |

## 1. Rules

- Small PRs, one milestone task each, requirement IDs in the PR body, tests marked `@pytest.mark.req("ID")`. Never push to `main` directly.
- Never forward the caller's token (IDN-003). No tokens in logs, audit or errors (IDN-004).
- Default deny; unknown and denied look the same (AUZ-001, TSK-002).
- Nothing deployment-specific in `src/`; publish-safe repo (NFR-PORT-001, NFR-PUB-001).
- When the SDK and the spec disagree, follow the simplest compliant option and write an ADR.

## 2. Milestones

### M0: Repository and CI

`uv` project (Python 3.12+), ruff, pyright, pytest, gitleaks with a GUID rule, GitHub Actions CI on 3.12 and 3.13, `/healthz`, `/readyz`, MIT licence, `CLAUDE.md`.

Acceptance: CI green on the first PR.

### M1: First vertical slice (local)

Registry from YAML with schema and card pin (REG-001..004), Entra token validation with the dev issuer (IDN-001..005), allow-list policy (AUZ-001), routing handler for send, stream, get, cancel, subscribe in both versions (PROTO-001..004), in-memory ownership store (TSK-001..004), JSON-lines audit (AUD-001/002), fixture agents (`examples/echo_agent`: one 1.0+0.3, one 0.3-only).

Acceptance: requirements §6 criteria 1 to 6 as offline tests; a local demo with two terminals (fixture agent, gateway) and a client script.

### M2: Governance

Small PRs, in this order (plan of 2026-12-15):

| PR | Scope | Requirements |
|---|---|---|
| M2a | SQL ownership store (PostgreSQL; SQLite locally) with Alembic, `a2agw db upgrade`, `a2agw tasks prune`; `ListTasks` from the store | TSK-004, TSK-005 |
| M2b | OPA policy decision point with fail-closed client, Rego policies and tests, parity with the in-process allow-list; async policy port. Per-skill authorization waits on [Q-03] | AUZ-003 |
| M2c | Audit hash chain in PostgreSQL and daily export (port of MCP Gateway M6e); write-once directory target now, blob container with WORM policy in M4 | AUD-002 |
| M2d | Security regression test per R1 SEC requirement, CI guard that each has one | SEC-004 |
| M2e | Registry in PostgreSQL; approval = merged pull request, `a2agw manifest apply` with state-transition checks and audited changes; kill switch for agents and callers; admin API `/admin/v1` (`A2a.Admin`); replicas poll a generation counter (ADR 0002) | REG-006, REG-007 |

Acceptance: requirements §6 criteria 1 to 6 still pass with the SQL store and OPA; two gateway replicas sharing one database agree on task ownership.

### M3: Delegation and traffic control

Signed delegation chain header with depth, loop and fan-out checks (DLG-001/002), admission store with rate, concurrency and per-root-task budgets (BUD-001/002), OpenTelemetry with `traceparent` downstream (OBS-001), request limits and timeouts (PROTO-005).

Small stacked PRs, in this order (plan of 2026-12-15):

| PR | Scope | Requirements |
|---|---|---|
| M3a | Request size limit (413), deadline for non-streaming downstream calls, idle timeout between stream events | PROTO-005 |
| M3b | `A2A-Gateway-Chain`: HMAC-signed root, path and holder; depth and loop checks; a caller is bound to the agent it runs (`agent:` in its manifest) | DLG-001 |
| M3c | Shared admission store (port of MCP Gateway ADR 0011): per-caller and per-agent rate and concurrency, per-root-task call budget and fan-out; 429 with `Retry-After`, audited | BUD-001, BUD-002, DLG-002 |
| M3d | OpenTelemetry over OTLP: inbound and downstream spans, `traceparent` sent downstream, `trace_id` in audit | OBS-001 |


### M4: Azure lab (needs owner approval)

Terraform for Container Apps in the MiniBank lab, signed images by digest (NFR-SEC-001), Entra app registrations, Key Vault for downstream credentials; onboard a first real agent ([Q-02]).

Owner decisions 2026-12-15: share MCP Gateway's lab platform; echo fixtures first, a real agent later (ADR 0006).

| PR | Scope | Requirements |
| --- | --- | --- |
| M4a | Entra sign-in to PostgreSQL, gateway and fixture images, lab registry, live tests | IDN-001, TSK-004 |
| M4b | Terraform (shared platform read only), lab scripts, images by digest | NFR-SEC-001 |
| M4c | `deploy-lab` workflow (OIDC identity, AcrPush), cosign keyless signing verified before rollout; image scan on every PR | NFR-SEC-001 |
| M4d | First real agent: payment-hold analyst with its own identity, tools through MCP Gateway (ADR 0007) | Q-02, IDN-003 |

### M5: Interoperability and hardening

Interop matrix against other A2A implementations (a2a-go / a2a-js samples), HTTP+JSON binding (PROTO-006), card signature verification (REG-008), DLP (SEC-005), load test (NFR-PERF-001).

Small stacked PRs, in this order (plan of 2026-12-22):

| PR | Scope | Requirements |
| --- | --- | --- |
| M5a | HTTP+JSON binding of A2A 1.0 for callers and for agents without JSON-RPC (ADR 0010) | PROTO-006 |
| M5b | Card signatures checked against keys pinned in the manifest | REG-008 |
| M5c | DLP on message parts: secrets and card numbers, port of MCP Gateway's rules | SEC-005 |
| M5d | Interop matrix with the JavaScript and Go SDKs, as callers and as agents (`tests/interop`, CI job `interop`) | PROTO-001, PROTO-002, PROTO-006 |
| M5e | Load test script, local and CI results (`docs/load-test.md`); the lab run needs the owner's approval | NFR-PERF-001 |

After M5: a chat orchestrator as a caller that discovers agents (ADR 0013, REG-005). In the lab since 2026-12-27.

With it: verified cards in the registry, description and skills in `GET /agents`, and background card checks (ADR 0014, REG-009). Operations: `docs/agent-cards.md`.

Next: the Model Gateway (ADR 0018 to 0020, MGW-001 to MGW-027). Its ordered pull requests G1 to G10 are in `docs/model-gateway.md`.

## 3. Reuse from MCP Gateway

| MCP Gateway | Reuse here |
| --- | --- |
| `identity/tokens.py` (JWKS cache, Entra checks, caller kinds) | Ported in M1, reduced to `agent` and `user` |
| `scripts/dev_token.py` | Ported in M1 |
| `policy/opa.py`, fail-closed rule | M2 |
| `audit/chain.py`, `audit/export.py` | M2 |
| Admission store (ADR 0011), circuit breaker | M3 |
| `telemetry.py` | M3 |
| CI, gitleaks config, signing workflow, Terraform patterns | M0, M4 |

Copied code keeps a header comment naming its origin. When both gateways have stable copies, extract a shared package (R2).
