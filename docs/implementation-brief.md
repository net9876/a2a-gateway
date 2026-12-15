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

OPA policy with fail-closed client (AUZ-003), PostgreSQL registry and ownership store (REG-007, TSK-004/005), `ListTasks`, card pin CLI (REG-006), audit hash chain and WORM export reused from MCP Gateway (AUD-002), SEC regression-test guard (SEC-004).

### M3: Delegation and traffic control

Signed delegation chain header with depth, loop and fan-out checks (DLG-001/002), admission store with rate, concurrency and per-root-task budgets (BUD-001/002), OpenTelemetry with `traceparent` downstream (OBS-001), request limits and timeouts (PROTO-005).

### M4: Azure lab (needs owner approval)

Terraform for Container Apps in the MiniBank lab, signed images by digest (NFR-SEC-001), Entra app registrations, Key Vault for downstream credentials; onboard a first real agent ([Q-02]).

### M5: Interoperability and hardening

Interop matrix against other A2A implementations (a2a-go / a2a-js samples), HTTP+JSON binding (PROTO-006), card signature verification (REG-008), DLP (SEC-005), load test (NFR-PERF-001).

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
