# ADR 0004: Traffic control

Date: 2026-12-15. Status: accepted (within the M3 scope the owner approved).
Requirements: BUD-001, BUD-002, DLG-002. Pattern: MCP Gateway ADR 0011 (shared admission
store), ported in `dataplane/admission.py`.

## Decision

1. **One admission per JSON-RPC call**, after the policy, the delegation chain (ADR 0003),
   the card and the size check, just before the call is dispatched.
   - It checks and debits every scope that applies, or none.
   - Card fetches and `GET /agents` are not counted.
2. **Scopes and defaults.** All values are settings; an empty value turns a limit off.

   | Scope | Key | Limits |
   |---|---|---|
   | caller | the principal's owner key (one agent, or one user through one app) | `A2AGW_CALLER_RATE` 120/min, `A2AGW_CALLER_CONCURRENCY` 32 |
   | agent | the target alias, all callers together | `A2AGW_AGENT_RATE` 600/min, `A2AGW_AGENT_CONCURRENCY` 64 |
   | root | the delegation root | `A2AGW_ROOT_CALL_BUDGET` 256 calls in total, kept until the root expires |
   | fanout | the delegation root, child calls only (depth > 1) | `A2AGW_ROOT_FANOUT` 16 in flight |

3. **Kinds of counter.**
   - **Rates** are token buckets, stored as GCRA (one timestamp per counter).
   - **Concurrency** is leases. A lease is released when the response has been sent (streams
     included) or the client went away. A replica that dies frees its leases after
     `A2AGW_ADMISSION_LEASE_SECONDS` (900).
   - **Budgets** never refill. A budget row is forgotten once its root expires;
     `a2agw tasks prune` deletes expired budgets and leases.
4. **Store.** With `A2AGW_DATABASE_URL` the counters live in the same PostgreSQL as
   everything else, shared by every replica: one transaction per admission, rows locked in key
   order. Without a database they are in memory, which is correct for one replica only.
5. **Answers.**
   - A refusal is **429** with `Retry-After` and `{"error": "rate_limited" |
     "concurrency_limited" | "budget_exhausted", "scope": ...}`.
   - It is audited as `access.limited`, with policy ID `a2agw.limit.<kind>` and the limit
     that refused the call.
   - If the store fails, the gateway refuses the call: **503** `admission_unavailable`,
     audited as `admission.unavailable`.

## Consequences

- An extra database round trip per call. MCP Gateway measured the admission at about 13 ms
  at p50 in its lab; NFR-PERF-001 is measured in M5.
- Per-agent limits in manifests (stricter than the defaults) are not in R1. The scope
  model allows them later without a schema change.
- A long stream holds a concurrency slot for its whole life. A stream longer than the lease
  time frees the slot early, which errs on the open side.
