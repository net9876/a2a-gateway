# Calls on behalf of the signed-in user

Decision and diagram: [ADR 0015](adr/0015-user-identity-end-to-end.md). MCP Gateway's side: `docs/user-identity-rollout.md` there. Everything is **off by default**; the lab has it on since 2026-12-27.

## Who decides what

| Point | Checks | Refusal |
|---|---|---|
| A2A Gateway: list, card, every call and follow-up | token; caller in `allowed_callers` and user role in `user_roles`; task and context owner | 401, 404, TaskNotFound |
| payment-hold-user | token for this agent, issued to the gateway, for a user | 401 |
| MCP Gateway: `tools/list` and `tools/call` | token; signed limits; agent grant and user role | tool hidden, denied |
| minibank-payments | token issued to MCP Gateway; the record is shared with this `tenant/user` | same answer as for an unknown payment |

## Check it locally

```bash
uv run pytest tests/test_user_identity.py
uv run python scripts/e2e_user_identity.py --mcp-gateway ../mcp-gateway --out trace.json
```

The second command starts both gateways, the agent and the payment server as separate processes. Entra, the model and MCP Gateway's policy engine are stand-ins. `trace.json` holds each check and the audit of one trace across the services.

## Settings

| Setting | Meaning |
|---|---|
| `A2AGW_OBO_CLIENT_ID` | The gateway's app registration, which trusts `A2AGW_AZURE_CLIENT_ID` |
| `A2AGW_OBO_AUDIENCES` | API named in a manifest to its application ID URI in the tenant (JSON) |
| `A2AGW_DELEGATION_KEY`, `_KEY_ID`, `_ISSUER` | Ed25519 seed (base64url) for the signed limits, its ID, and the issuer (default: public URL) |
| `A2A_GATEWAY_USER_SCOPE` (chat) | Calls go out for the user. Refused together with the localhost-only settings |

The agent's settings are listed at the top of `agents/payment_hold/server.py`.

## Rollout in the lab

Each step needs the owner's approval. Two container apps are added; both scale to zero, so they cost only while they run.

1. Merge both pull requests. Nothing changes for callers: the new agent and the new MCP server are not approved, and the Terraform switches are off. The next apply does add the new scope and roles to the Entra apps, assigned to nobody.
   Then run `deploy-lab` here once: Terraform creates the new agent from the payment-hold image that is running, and an image from before this feature does not know the user mode.
2. Here, in `terraform.tfvars`: `user_identity_enabled = true`, the users in `chat_user_object_ids` (may sign in) and in `payments_user_object_ids` (may use the agent). **From this apply on, the chat calls as the user and no longer reaches `payment-hold`**, so its users see no agent until step 6. Run `./scripts/lab-deploy.ps1`. It creates the signing key in Key Vault.
3. Print the public key. The private key stays in the shell's environment only:
   ```powershell
   $env:A2AGW_DELEGATION_KEY = az keyvault secret show --vault-name <vault> --name delegation-key --query value -o tsv
   uv run a2agw delegation-key public
   Remove-Item Env:A2AGW_DELEGATION_KEY
   ```
4. In MCP Gateway, follow its `docs/user-identity-rollout.md` with that key and `terraform output user_identity`.
5. Set the variable `LAB_USER_IDENTITY=true` in the GitHub environment `lab` of both repositories.
6. In reviewed pull requests, change `minibank-payments` to `approved` (MCP Gateway) and `payment-hold-user` to `state: approved` (here). Run both `deploy-lab` workflows, MCP Gateway first.

## Smoke test

With two users, A (the payment is shared with them) and B (it is not), both in `payments_user_object_ids`, and a chat user C who is not:

1. A asks "Why is PAY-1042 on hold?" and gets the reason with evidence.
2. B asks the same. The same agent answers that no record could be read.
3. C signs in and is told that no agent is available.
4. `GET /agents/payment-hold-user/.well-known/agent-card.json` with the token of `a2agw-orchestrator-lab` answers 404.
5. Find A's trace ID in the audit of both gateways: same user, tenant and chain, no token and no payment content.

New federated credentials can take some minutes to work. Until then the gateway answers 503 `user_token_unavailable`; the audit event `identity.unavailable` has the reason.

## Rollback

- **At once:** `a2agw suspend agent payment-hold-user --reason "…"`.
- **Back to calls as the application:** `user_identity_enabled = false`, `LAB_USER_IDENTITY=false`, apply. The chat gets its application role back and uses `payment-hold` again. Set the agent back to `state: pending`.
- **Rotate the signing key:** add the new public key to MCP Gateway beside the old one, change the secret and `A2AGW_DELEGATION_KEY_ID`, then remove the old public key after ten minutes.
- There is no database migration in this repository for this feature.
