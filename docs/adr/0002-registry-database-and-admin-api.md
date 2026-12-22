# ADR 0002: Registry in the database, approval through Git, kill switch and admin API

Date: 2026-12-15. Status: accepted (owner decision, Collab `01M9XBZK1N8ZX54HZ7W1XZVHJZ`).
Requirements: REG-006, REG-007. Pattern: MCP Gateway ADR 0004 and ADR 0005.

## Context

REG-007 asks for a registry in PostgreSQL with an approval workflow and audited changes, but
does not say who approves or what the admin interface looks like. The gateway has one owner.

## Decision

1. **A merged pull request is the approval.** Manifests stay in `registry/` and are reviewed
   in Git. `a2agw manifest apply` (or the admin API, or start-up) makes the database match them:
   one transaction, idempotent, state transitions checked (`pending → approved`,
   `approved → pending | suspended | retired`, `suspended → approved | retired`; `retired`
   is final, except after a missing manifest: ADR 0008). An agent new to the database may start in any state, so a rebuild from Git
   works. A removed agent manifest retires the agent; a removed caller is deleted. A new
   card pin is approved the same way: `a2agw pin <alias>` prints it, the owner commits it.
2. **Every change is recorded** in `admin_audit` with actor, action, target, before and
   after state. On PostgreSQL the table is append-only (trigger, migration 0003).
3. **Kill switch.** `suspension` rows switch an agent (alias) or a caller (name) off on every
   replica. The gateway checks them before the policy decision point (policy
   `a2agw.suspended`; the agent answers 404 like an unknown one, REG-002). The registry sent
   to the policy decision point also marks the agent `suspended` and drops the caller from
   every allow-list, so OPA refuses them too.
4. **Propagation by polling.** `registry_state.generation` increases with every change.
   Each replica reads it every `A2AGW_REGISTRY_REFRESH_SECONDS` (default 10) and reloads
   when it moved; the replica that served an admin request reloads at once.
5. **Admin API `/admin/v1`** (agents, suspensions, manifest apply with dry run, recent
   changes), mounted only when the registry is in the database. Same Entra token checks as
   the data plane; the caller must be a registered caller acting as itself with the
   `A2a.Admin` app role, recorded as `caller:<name>`. Users are refused. Every request,
   allowed or not, is in the gateway audit stream. The CLI has the same operations for
   operators with database access (actor `cli:<OS user>`).

Anything that makes the gateway stricter (suspend) may go through the API at once; anything
that widens access goes through a pull request.

## Alternatives rejected

- Approval in the database with requester ≠ approver: needs human admin sign-in; with one
  owner it would mean approving one's own requests.
- Approval by each agent's owner: for many teams, not this lab.
- CLI only: no HTTP surface for automation and M4.
- Full create/update/delete API: only makes sense with database approvals.

## Consequences

- Git history is the approval record and survives a database rebuild after destroy.
- Suspensions are runtime state: they survive restarts, not a rebuild. A permanent block
  belongs in the manifest (`state: suspended` or `retired`, or a removed caller).
- Without a database the gateway reads `registry/` at start-up as before (no admin API).
- Human admins over HTTP need a user-token path with privileged access (R2).
