# ADR 0003: Delegation chain

Date: 2026-12-15. Status: accepted (within the M3 scope the owner approved).
Requirements: DLG-001; prepares DLG-002 and BUD-001 (root task budgets, M3c).

## Context

Agents behind the gateway may call other agents through the gateway. Without a link between
those calls, the gateway cannot see depth, loops (A calls B calls A) or how many calls one
original request has caused. A2A has no standard field for this. The gateway sees only HTTP
requests from authenticated callers.

## Decision

1. **The gateway sends a signed header on every downstream call:** `A2A-Gateway-Chain:
   v1.<payload>.<signature>`.
   - The payload holds three things:
     - the root ID `r`, minted when a call arrives without a chain;
     - the aliases on the path `p`; the last one is the *holder*, the agent the value was
       sent to;
     - the expiry `e`, set once at the root (`A2AGW_CHAIN_TTL_SECONDS`, one hour).
   - The signature is HMAC-SHA256 with `A2AGW_CHAIN_KEYS`. The first key signs and every key
     verifies, so keys can be rotated.
   - HMAC is enough because only the gateway verifies its own values. Agents treat the
     value as opaque.
2. **Agents pass the value back** on their own calls through the gateway, as they pass
   `traceparent`.
3. **A caller is bound to the agent it runs.** A caller manifest may name that agent
   (`agent: <alias>`).
   - A chain is accepted only from the caller whose `agent` is its holder.
   - Users and unlinked callers presenting a chain are refused, so a value cannot be replayed
     by anyone else.
4. **Checks on a call to `target`**, after authentication and the policy decision:
   - an invalid, expired or someone else's chain gets **400** `invalid_delegation_chain`;
   - a target already on the path gets **403** `delegation_loop`;
   - a path that would exceed `A2AGW_MAX_DELEGATION_DEPTH` (4) gets **403**
     `delegation_depth_exceeded`.

   Running the policy first keeps unknown and forbidden agents indistinguishable (AUZ-001).
   Every refusal is audited as `delegation.rejected`, with policy ID `a2agw.<code>`.
5. **An agent that calls without a chain starts a new root, with itself as the first hop.**
   A call back to it is then a loop too. The depth limit counts that originating agent.
6. **Audit:** every `a2a.call` event records `root_id` and `depth`.

## Consequences

- An agent can drop the header and start a fresh root. The gateway cannot force
  propagation; the per-caller limits (M3c) still bound it.
- Every replica needs the same `A2AGW_CHAIN_KEYS`. Without keys the gateway uses a random
  per-process key and logs a warning. That is fine for one local replica only; in Azure the
  keys come from Key Vault (M4).
- The header can be read by the agent (no secrets in it: root ID and aliases).
