# Model Gateway: rollout in the lab

Status on 2026-12-31: **steps 1 to 4 are done.** The service runs in the lab and `payment-hold` asks it; the other agents and the chat still ask their model endpoint. The owner approved steps 1 to 6; step 7 needs its own approval. Result: [below](#in-azure-2026-12-31).

| Switch | Where | Off means |
|---|---|---|
| `model_gateway_enabled` | `terraform.tfvars` | no resource, no role, no new setting |
| `model_gateway_agents` | `terraform.tfvars` | the agents named here ask the gateway, all others their model endpoint |
| `LAB_MODEL_GATEWAY` | GitHub environment `lab` | the workflow does not build or roll out the image |
| state, profile, candidates | `deploy/lab/model-registry/`, by pull request | which model answers whom |
| `modelgw suspend` | database, within seconds | kill switch for one model, deployment, profile or caller |

## What the first apply creates

- Container app `a2agw-models`: internal ingress, 0 to 1 replica, own identity. Container Apps job `caj-a2agw-models-db`, started by hand or by the workflow.
- Database `a2agw_models` on the existing server. The service's role may read and write rows and cannot change the schema or the history of changes.
- Entra application `a2agw-models-lab` with the scope `Models.Access` and the roles `Models.Call` (agents) and `Models.Users` (chat users); pre-authorized for the chat and the payment-hold agent.
- On the A2A Gateway's application one new role, `A2a.GrantStatus`, for the new identity only.
- `Cognitive Services OpenAI User` on the Azure AI account and `AcrPull` for the new identity. Rights of the deployment workflow on the new app, job and identity.

**Cost.** No resource has a fixed monthly price. Pay per use: container seconds while it is awake, log lines, and the model tokens the agents use today already. The database shares the server that runs anyway.

**Waiting.** It scales to zero. The first call after a pause also waits for its start: 77 s measured, 30 s of it after the program was up, because Azure wants three good readiness checks by default (now one). The agents wait 90 seconds (`MODEL_GATEWAY_SECONDS`). An agent and the chat wake it as soon as a question arrives (`GET /healthz`, no token, no content), so that this start and the one of the tools overlap.

## Steps

1. **Before.** Merge the pull requests. Compare the registry with the account, with reading rights only:

   ```bash
   uv run modelgw validate --registry deploy/lab/model-registry
   uv run modelgw drift lab-foundry=<resource ID of the Azure AI account> --registry deploy/lab/model-registry
   ```

   `modelgw drift` reports automatic version upgrades. After such an upgrade the gateway refuses the deployment, so turn them off first.
2. **Create it, without users.** `model_gateway_enabled = true`, then `./scripts/lab-deploy.ps1`. The script builds the image, prepares the database first and shows the plan before it changes anything. Expected in the plan: additions, and in-place changes of the A2A Gateway (one new setting, one new role). A plan that replaces or destroys something is wrong: stop.
3. **Workflow.** Set `LAB_MODEL_GATEWAY=true` in the GitHub environment `lab` and run `deploy-lab`. From now on the image is signed and rolled out by digest.
4. **First agent (canary).** `model_gateway_agents = ["payment-hold"]` and apply. This agent works without a user and nothing in the chat depends on it. Smoke test below. It makes the **first paid call through the gateway**.
5. **Second agent.** Add `"payment-hold-user"`. Repeat the two-user test of [user-identity.md](user-identity.md).
6. **The chat.** Add `"chat"`. It then asks for `offline_access` at sign-in, so everybody signs in again.
7. **Close the way around.** When all three have run for a while: remove the agents' own role on the Azure AI account (`payment_hold_model`, `payment_hold_user_model`, `chat_model`). Not written yet; it is a separate pull request, because it ends the quick way back.

Later, not part of this: `budget: required` (needs the shared ledger), `mode: cascade` and other models (need a paid evaluation).

## Smoke test after steps 4, 5 and 6

- The agent answers a question about PAY-1042 with the policy it answered with before.
- The log of `a2agw-models` has one line for each call, with `decision: allow`, model, versions and cost. It has no question and no answer.
- **The first line also shows the model name Azure returns.** The registry expects `gpt-4.1-mini-2025-04-14`. If Azure writes it in another way, the calls fail with `model_mismatch`: take the agent out again and correct the manifest.
- A chat user without the payment role gets no payment data.

## Examples

A second model for the agents, by pull request (`deploy/lab/model-registry/profiles/standard.yaml`):

```yaml
id: standard
version: 2                                  # each change is a new version
mode: static
candidates: [lab-gpt-4.1-mini, lab-gpt-5-nano]   # the second one only if the first cannot answer
callers: [lab-chat-user, lab-payment-hold, lab-payment-hold-user]
limits: {max_attempts: 2, deadline_seconds: 30, max_cost_micro_usd: 50000, max_output_tokens: 2000}
```

The deployment has to be `approved` with a valid evaluation, or the gateway does not use it. To try a model with one agent first, add a profile with only that caller and give the agent its name (`MODEL_PROFILE`, in `model_gateway.tf`).

Kill switch, in a running replica:

```bash
az containerapp exec -g <resource group> -n a2agw-models --command "modelgw suspend deployment lab-gpt-4.1-mini --reason incident"
az containerapp exec -g <resource group> -n a2agw-models --command "modelgw suspensions"
az containerapp exec -g <resource group> -n a2agw-models --command "modelgw reinstate <id>"
```

Without a running replica nobody is asking a model at that moment; the next question starts one.

## Way back

| What is wrong | Do | Effect |
|---|---|---|
| one agent answers badly or slowly | take it out of `model_gateway_agents`, apply | it asks its model endpoint again |
| one model misbehaves | `modelgw suspend`, then a pull request | refused within seconds |
| a new image | roll out the previous digest with `az containerapp update --image`. After a migration first `modelgw db downgrade <revision>` with the administrator's identity | |
| a new registry | revert the pull request and roll out: a revert is newer, so it is applied | |
| all of it | empty `model_gateway_agents` and apply; then `model_gateway_enabled = false`, `LAB_MODEL_GATEWAY=false` and apply | the second apply **deletes the database** with the history of changes; the audit lines stay in the log |

After step 7 the first and the last row need the agents' roles back first.

## Checked how

| | |
|---|---|
| Terraform | `terraform validate` and `terraform test` in CI, with mock providers: off creates nothing and changes no agent; agents move one at a time. No plan against Azure yet |
| The service's database role | on PostgreSQL in CI, with stand-ins for Azure's functions |
| Everything between the agents and the model | `scripts/e2e_model_gateway.py`, real processes, stand-in models |
| In Azure | steps 1 to 4, next section. Not yet: on-behalf-of for the new application, the chat, the early wake-up |

## In Azure, 2026-12-31

- First plan: 24 to add, 2 to change (new role and setting of the A2A Gateway), 0 to destroy. Before it, the plan with the switch off showed no difference. `modelgw drift`: no difference.
- Three of the four deployments may change their version by themselves (`OnceNewDefaultVersionAvailable`). Not changed, because other projects use the account too; after such a change the gateway refuses the deployment.
- `payment-hold`, asked "Why is PAY-1042 on hold?": the answer and the evidence are right (`BEN_VERIFICATION`, `MB-BEN-001`). Azure returns the model name the registry expects.
- Everything asleep: **failed** after the agent's 150 s. MCP Gateway (51 s), Model Gateway (77 s) and the tool server started one after another. Then 52 s with some apps awake and 3.9 s with all awake.
- Seven calls, 0.0014 USD by the registry's prices. The log lines have model, versions, tokens and cost, and no question or answer.
