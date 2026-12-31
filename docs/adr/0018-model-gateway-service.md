# ADR 0018: Agents reach models only through a Model Gateway, a service of its own

Date: 2026-12-30. Status: proposed (accepted when this pull request is merged). Requirements: MGW-001 to MGW-006, IDN-003, IDN-004, AUZ-004. Builds on ADR 0015, 0016 and 0017. Design: [`docs/model-gateway.md`](../model-gateway.md). Companions: ADR 0019 (registry), ADR 0020 (routing and budget).

## Context

Two agents call a model. Each holds the address and the deployment name, and its managed identity may use **every** deployment of the Azure AI account:

| Model call | Code | Calls | Goes to |
| --- | --- | --- | --- |
| Choice of an agent (first selection, follow-ups, one correction) | `Planner.decide` | 1 or 2 per turn | `MODEL_DEPLOYMENT` |
| Summary of a long chat (off by default) | `Planner._compact` | at most 1 per turn | the same |
| Payment-hold analysis, a loop with tools | `Analyst._loop` | up to 5 per task | the same |

There are no embedding calls. The two gateways and the three agents of ADR 0016 call no model.

So nobody can say centrally which model may see which data, switch a model off, change a model without a rollout of every agent, or limit what a task spends. It is also soon a practical problem: the model in use, `gpt-4.1-mini` 2025-04-14, retires on 2027-04-14.

## Decision

1. **A separate service, `modelgw`.** Agents ask for a *profile* (`fast`, `standard`, `advanced`, `embedding`). Only the service knows deployments, and only its identity may call them.
2. **In this repository, as its own package and image** (`src/modelgw`, `docker/model-gateway.Dockerfile`), with its own identity, database and migrations. It may import a short, tested list of `a2agw` modules (token checks, audit, telemetry, database sign-in). `a2agw` never imports `modelgw`. Moving it to its own repository later means moving that list to a package.
3. **Control plane and data plane are one process, two surfaces.** Manifests in Git are the approval; the database is what replicas enforce; the admin API can only make things stricter (ADR 0002).
4. **The contract is a strict subset of the OpenAI Chat Completions and Embeddings formats,** version `1`. The agents already speak it, so a change of address, token and model name is enough. Unknown fields are refused, not passed on. Addresses, deployment names and keys are not part of it.
5. **Who is asking comes from tokens, never from the body.**
   - The application: an Entra token for the Model Gateway's own audience, from a managed identity.
   - The user: a delegated token of the same audience. The chat gets it at sign-in, an agent by on-behalf-of exchange, as for the MCP Gateway. A caller registered as acting for users is refused without one.
   - The task, branch and grant: the signed grant, checked with the A2A Gateway on every call, like a tool call (MCP Gateway ADR 0019). The body may carry a correlation ID. It is written to the audit as unproven and opens nothing.
6. **The service runs no tools and keeps no content.** Tool definitions, calls, IDs and results pass through unchanged. Logs, audit, spans and errors carry sizes, names, versions and reason codes.
7. **It fails closed.** No registry, no answer about a grant, no budget where one is required: no model call. Agents have no way around it in gateway mode; a direct endpoint configured next to the gateway's address stops the agent at start.
8. **Off by default, per agent.** `MODEL_GATEWAY_URL` turns it on. Without it an agent works as today.

## Alternatives

| Option | For | Against |
| --- | --- | --- |
| **Library in each agent** | no new hop, no new service | every agent keeps the right to call every model; a switch-off needs a rollout; limits cannot be enforced against the agent that holds them |
| **Module inside the A2A Gateway** | nothing new to run | the process that must not see prompts (ADR 0017) would see all of them, and its identity would gain access to models |
| **Azure API Management, AI gateway** | token limits, load balancing, circuit breaker, metrics, ready made; the usual choice at enterprise scale | does not know our grants, users' tasks or data classes; counters are kept per gateway and region; another platform to pay and run in a lab that scales to zero. It can stand **in front of** the deployments later: the registry's endpoint then names it |
| **Foundry model router** | picks a model by prompt, no code | the choice is not ours to explain or restrict per data class and task; routing fee per input token; one provider |
| **Own repository** | clean ownership | a third copy of token checks, audit and deployment code while one person owns all of it |

## Consequences and limits

- **One more hop, and one more app that sleeps.** Scaling to zero stays (owner, 2026-12-22 and 2026-12-30), so the first question after a pause waits for one more start. Measured before the switch, not guessed.
- **It is a single point of failure** for every agent that uses it. More replicas share the database. Losing the database stops model calls, by design.
- **It sees all prompts.** That is why it stores none and has its own identity.
- **No new fixed Azure cost is planned:** one Container App with minimum 0 and a database on the existing server. The app costs money while it runs.
- **Bypass is closed only by taking rights away.** Until the agents' role `Cognitive Services OpenAI User` is removed, the gateway is a convention. That is a change of access rights and needs the owner's approval, after the switch has proven itself.
- **Rollback:** unset `MODEL_GATEWAY_URL`. This works only while the agents still have their own right to the models, so that right goes last.
