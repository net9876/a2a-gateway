# ADR 0019: The model registry separates the model, its deployment and what agents ask for

Date: 2026-12-30. Status: proposed (accepted when this pull request is merged). Requirements: MGW-010 to MGW-015. Uses ADR 0002 (approval in Git) and ADR 0008 (release order). Part of ADR 0018.

## Context

"gpt-4.1-mini" in an agent's settings says three things at once: a model, a place where it runs, and what it is used for. They change at different times and for different reasons. Prices change without any of them changing.

## Decision

1. **Five kinds of manifest** in `model-registry/` (samples) and `deploy/lab/model-registry/` (the lab), each with a JSON schema:

   | Kind | Says | Example |
   | --- | --- | --- |
   | `models/` | family and exact version, provider, modalities, tools, structured output, reasoning, tokenizer, input and output limits, vector dimensions, provider's retirement date, sources | `gpt-4.1-mini-2025-04-14` |
   | `prices/` | micro-USD per million tokens: input, cached input, cache write, output, long-context tiers; source, date checked, valid until | `azure-gpt-4.1-mini-regional`, version 1 |
   | `deployments/` | model, price, endpoint **reference**, region, where data is processed, allowed data classes and tasks, quota, state, evaluation and its expiry | `lab-gpt-4.1-mini` |
   | `profiles/` | what an agent may ask for: ordered candidates, routing mode, limits, callers | `standard` |
   | `callers/` | an application: the variable with its client ID, whether it acts for users, the highest data class it handles | `lab-chat-user` |

   Beside them, one `policy.yaml` says where data of each class may be processed: in the deployment's region, in the US, in the EU or anywhere.

2. **An endpoint is a name.** The address behind it is configuration of the service (`MODELGW_ENDPOINTS`), so the repository holds no account names, and no manifest can point to a new host. A manifest with something that looks like a credential is refused. So is a made-up model (`fixture: true`), unless a test or a local run asks for it.
3. **Money is an integer:** micro-USD, rounded up per call. A price without a source, or past `valid_until`, is stale. A stale price makes its deployment ineligible wherever a budget must be enforced.
4. **States** `pending`, `approved`, `suspended`, `retired`, with ADR 0002's transitions. Only a merged pull request approves. `approved` needs an evaluation reference that has not expired; the one exception is named as such in the manifest (`evaluation: {status: grandfathered, valid_until: …}`), for the model already in use.
5. **A deployment stops being eligible on its own** when the model's retirement date has passed, or its evaluation has expired. There is a warning 60 days ahead. Dates are checked when a call is made: `modelgw validate` warns and still passes, so CI does not start to fail on a calendar day.
6. **Drift is found, not fixed.** `modelgw drift` compares manifests with what the provider lists (model, version, SKU, automatic upgrades) and reports. It needs read access to the account's management API, so it runs with an operator's sign-in, not the service's. The model name and version in each answer are compared on every call: another one than registered blocks the deployment.
7. **Health is not approval.** Errors, latency and circuit state live in their own table, expire by themselves, and can only take a deployment out for a while.
8. **Rapid stop:** `modelgw suspend deployment|model|profile|caller <name>`. It raises the registry generation, which replicas poll every few seconds. It survives restarts. Going back to an earlier registry is a reverted pull request.
   A manifest whose file is removed keeps its row, marked as removed. So a retired deployment cannot return as a new one.
9. **Every change** goes to an append-only audit table with actor, before and after. Every call's audit event names the versions of profile, deployment, price and policy it used.
10. **Callers see profiles only.** `GET /v1/models` lists the ones the caller may use, with limits. Deployments, regions and prices are visible to administrators.

## Alternatives

- **One file per model with everything in it.** Shorter for four models. Changing a price would look like changing an approval.
- **Ask the provider for its catalog at run time.** Always current, and approval would mean nothing.
- **Reuse the A2A Gateway's registry tables.** Two services would share a schema, which ADR 0016 rejected for grants.

## Consequences

- A new model version is a new manifest and a new evaluation. That is slow on purpose.
- Prices have to be checked by a person or a job. The public Azure price list has them; the check date is in the manifest.
- Facts below come from Microsoft's pages of 2026-12-16 and the Azure retail price list, read on 2026-12-30. See the table in [`docs/model-gateway.md`](../model-gateway.md#deployments-in-the-lab).
