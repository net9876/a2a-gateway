# One task across several agents

Decision and sequence diagram: [ADR 0016](adr/0016-task-grants-across-agents.md). MCP Gateway's side: `docs/task-grants.md` there. **Off by default** (`multi_hop_enabled`). Builds on [user identity](user-identity.md).

The demo task is `explain-payment-hold`: chat → payment-lead → fraud-check → compliance-check. Each agent reads one thing with one tool.

| Agent | Permission | Tool | Argument allowed |
|---|---|---|---|
| payment-lead | `payment.hold.read` | `minibank-payments.get_payment` | the payment of the task |
| fraud-check | `payment.risk.read` | `minibank-payments.get_risk_signals` | the payment of the task |
| compliance-check | `compliance.policy.read` | `minibank-policy-mcp.get_hold_policy` | `BEN_VERIFICATION` |

## Task policies

`registry/tasks/<task>.yaml`; the lab's are in `deploy/lab/registry/tasks/`. `explain-payment-hold.yaml` is the commented example, `release-payment.yaml` a protected task that is always refused. `a2agw validate` checks a policy against the agents and callers: unknown names, tools an agent does not have, paths its manifest does not allow. To change one, raise `version`. Running tasks then end with `policy_changed`.

## The API for an application that starts tasks

```http
POST /v1/task-requests            (user token, application listed in initiators)
{"task": "explain-payment-hold", "resource": {"type": "payment", "id": "PAY-1042"},
 "message": "<what the user wrote>", "request_id": "<8 to 64 characters, new for each request>"}
-> 201 {"root_id", "grant_id", "grant", "agents", "permissions", "expires_at", ...}
DELETE /v1/task-requests/{root_id}   the user ends the task
```

Send `grant` as `A2A-Gateway-Grant` with every call for this task. `GET /agents` lists under `tasks` what the user may start.

| Answer | Meaning |
|---|---|
| 409 `clarification_required` | `reason`: `resource_missing`, `resource_ambiguous`, `resource_mismatch`, `intent_unclear`. Ask the user |
| 403 `approval_required` | protected task, no verified approval |
| 403 `task_not_allowed` | application, task or user role |
| 403 `grant_required`, `grant_invalid`, `grant_not_held` | missing, broken, or somebody else's grant |
| 403 `grant_revoked`, `grant_expired`, `grant_suspended`, `policy_changed` | the task has ended |
| `budget_exhausted`, `depth_exceeded`, `retries_exhausted`, `message_reused` | limits of the task |
| 503 `grants_unavailable` | no database; nothing is allowed |

## Check it locally

```bash
uv run pytest tests/test_task_grants.py
uv run python scripts/e2e_multi_hop.py --mcp-gateway ../mcp-gateway --out trace.json
```

The script runs both gateways, the three agents and both tool servers as separate processes and plays a compromised agent. Entra, the chat's model and MCP Gateway's policy engine are stand-ins. `--database-url` uses PostgreSQL instead of a SQLite file.

## Rollout in the lab

Each step needs the owner's approval. Three container apps are added; they scale to zero and use no model. The first question after a pause can take some minutes, because seven apps start one after another.

1. Merge both pull requests. Run `deploy-lab` in MCP Gateway, then here. Migrations: `0014` there, `0007` here. The new agents are registered but have no address yet, so nobody sees them.
2. Here, in `terraform.tfvars`: `multi_hop_enabled = true` and `mcp_gateway_identity` (MCP Gateway: `terraform output gateway_identity_name`, after its next apply; or `az identity list -g <rg> --query "[?starts_with(name,'id-mcpgw-') && !contains(name,'stdio')].name" -o tsv`). Run `./scripts/lab-deploy.ps1` and read the plan: three Entra applications, identities and apps, one role assignment for MCP Gateway, new settings on the gateway. Nothing is destroyed.
3. In MCP Gateway, follow its `docs/task-grants.md` with `terraform output multi_hop`.
4. Set `LAB_MULTI_HOP=true` in the GitHub environment `lab` of this repository.

## Smoke test

With A (PAY-1042 is shared with them) and B (it is not), both payment users:

1. A asks "Have fraud and compliance review the hold on PAY-1042." The answer has the hold reason, the risk signals and the policy.
2. B asks the same: no record could be read. The audit shows no call to `fraud-check`.
3. A asks "Release PAY-1042." The chat asks back and no agent is called.
4. The audit here has one `root_id` for A's task: three `a2a.call` events with three agents. MCP Gateway's audit has three tool calls whose grants are the `mcp_grant` of those events. One user, no token and no payment content.
5. `a2agw grants show <root_id>` shows seven grants and `agent_calls: 3, tool_calls: 3`. `a2agw grants revoke <root_id> --reason test` ends it.

**Azure result, 2026-12-29 (points 1 to 4 passed).** The tenant accepts the chain of exchanges.

- A: `payment-lead`, `fraud-check` and `compliance-check` each called once, at depth 1, 2 and 3, under one `root_id`. Three tool calls (`get_payment`, `get_risk_signals`, `get_hold_policy`), each confirmed by this gateway. About three minutes from the start of the task to the last hop, most of it cold starts.
- B: `get_payment` was refused by the payment server. No other agent was called.
- "Release PAY-1042": `clarification_required`, no agent called.
- The logs of the lab apps have no token, risk signal or text of the question.

**Checked locally only:** revoked, expired and swapped grants, wrong audience, replaced resources, cycles, and budget races. Point 5 was not run in Azure.

## Operations

- End one task or branch: `a2agw grants revoke <root or grant ID> --reason "…"`, or `POST /admin/v1/task-grants/{id}/revoke`. Both gateways refuse it from the next call on.
- End all tasks through an agent: `a2agw suspend agent fraud-check --reason "…"`.
- `a2agw tasks prune --days 30` also removes old grant trees.

## Rollback

- **At once:** `a2agw suspend agent payment-lead --reason "…"`. The chat's other agents go on.
- **Remove:** set `multi_hop_enabled = false` and `LAB_MULTI_HOP=false`, apply. In MCP Gateway take out the three agents and `grant_authority`.
- **Older image:** it cannot read the new manifests, so run `a2agw db downgrade 0006` first. That drops the grant tables and removes the agents and callers that need them. Everything else stays.
