# Model Gateway

Status, 2026-12-30: the registry and the service with static profiles are written (steps G2 to G6 of the plan). **Nothing is deployed, and no agent uses it.** Decisions: ADR [0018](adr/0018-model-gateway-service.md) (service), [0019](adr/0019-model-registry.md) (registry), [0020](adr/0020-model-routing-and-budget.md) (routing and budget). Collab task `01MB2D9YF4YQKRGSGMY9395QJB`.

An agent asks for a kind of model. The Model Gateway decides which approved deployment answers, calls it with its own identity, and records what was used. It runs no tools and keeps no content.

## Components and trust boundaries

```mermaid
flowchart LR
    U[User] --> C
    subgraph agents [Agents: may ask for a profile, hold no right to a model]
        C[Chat orchestrator]
        P[Payment-hold agent]
    end
    subgraph planes [Enforcement points: each checks for itself]
        A[A2A Gateway<br/>agents, tasks, grants]
        M[Model Gateway<br/>profiles, routing, usage]
        T[MCP Gateway<br/>tools, arguments]
    end
    subgraph data [State]
        DA[(a2agw)]
        DM[(a2agw_models<br/>registry, health, audit)]
        L[(shared budget ledger<br/>not built)]
    end
    subgraph ext [Providers]
        F[Azure AI Foundry deployments]
        B[Amazon Bedrock<br/>adapter, offline only]
    end
    C -->|user token| A
    A -->|exchanged token| P
    P -->|exchanged token| T
    C -->|token for the Model Gateway| M
    P -->|token for the Model Gateway| M
    M -->|is this grant valid?| A
    M --> DM
    M -.-> L
    A --> DA
    M -->|own managed identity| F
    M -.-> B
    G[Git: merged pull request] -->|approval| DM
```

| Boundary | What is not trusted | Check |
| --- | --- | --- |
| Agent to Model Gateway | everything in the body | token (audience, caller, user), strict schema, profile's callers |
| Model Gateway to A2A Gateway | nothing cached | grant status asked on every call that carries one |
| Model Gateway to provider | the answer | model name and version, tool calls against the request, usage present |
| Git to database | direct edits | merged pull request, schema, state transitions, audit |

## Deployment

One Container App `a2agw-models`, internal ingress, minimum 0 replicas, own managed identity, own database `a2agw_models` on the existing server, image signed and rolled out by digest like the others. Off by default in Terraform (`model_gateway_enabled`). In the plan, no resource with a fixed monthly price.

## Contract, version 1

| Endpoint | |
| --- | --- |
| `POST /v1/chat/completions` | generation, with or without `stream` |
| `POST /v1/embeddings` | vectors; the profile pins model, version and dimensions, and an index stores the `vector_space` it was made with |
| `GET /v1/models` | profiles this caller may use, with limits |
| `/admin/v1/…` | suspend, reinstate, registry state, decisions; role `Models.Admin` |

Accepted for generation: `model` (a profile), `messages`, `tools`, `tool_choice`, `parallel_tool_calls`, `response_format`, `max_completion_tokens`, `stream`, and `gateway` with `version`, `purpose`, `data_class`, `deadline_ms`, `correlation_id`, `escalate_from`. Anything else is `400 unsupported_field`. `purpose` is one the caller is registered for; it may be left out if there is only one. `gateway.escalate_from` names the decision of an answer that was not good enough. It works once, for the same caller and user, with a `cascade` profile.

A stream sends the usage and the `gateway` part in one last piece with an empty `choices`, then `[DONE]`. Nothing is sent before the model has named itself. A `cascade` profile does not stream, because its answer is checked first.

A condition the provider cannot express is never dropped: such a deployment is refused with the reason `provider_cannot` (Bedrock: `tool_choice: none`, `parallel_tool_calls: false`, `response_format`). Embeddings with another number of dimensions than registered stop the deployment.

The same for a grant: until it can be checked (G7), a request that carries one is refused with `gateway_unavailable`. A profile with `budget: required` is refused until there is a ledger.

Headers: `Authorization`, `Idempotency-Key` (required), `traceparent`, and `A2A-Gateway-Grant` or `A2A-Gateway-Delegation` when the work belongs to a task.

The answer has the OpenAI shape. `model` is the profile. `gateway` holds the decision ID, reason codes, attempts, and versions of registry entries. The deployment's name is only in the audit.

| Error `code` | HTTP | Agent's reaction |
| --- | --- | --- |
| `unsupported_field`, `invalid_request` | 400 | bug |
| `unauthorized` | 401 | |
| `forbidden` | 403 | admin API only: the role is missing |
| `unknown_profile` | 404 | also when the caller may not use it |
| `already_dispatched` | 409 | give up this call |
| `context_overflow` | 413 | rebuild once within `limit_tokens` |
| `request_too_large` | 413 | bug, or rebuild within `limit_bytes` |
| `no_eligible_deployment` | 422 | tell the user; `reasons` says why |
| `content_filtered` | 422 | the provider's filter refused the request; tell the user |
| `grant_refused` | 403 | stop the task |
| `budget_exceeded` | 402 | stop the task |
| `rate_limited` | 429 | `Retry-After` |
| `provider_unavailable`, `deadline_exceeded` | 502, 504 | tell the user |
| `gateway_unavailable` | 503 | registry, grants, used keys or ledger cannot be asked |

Every error says `x-should-retry: false`, so the OpenAI client does not repeat a call by itself.

A stream that breaks ends with one `error` event and no `[DONE]`. If the client goes away, the provider call is cancelled and its cost counts as unknown.

### Adapters

An adapter turns a checked request into one provider call and the answer back into the contract, tool-call IDs unchanged. It does not retry, route or log.

- **Azure OpenAI in Foundry**, through its `v1` endpoint with a managed identity.
- **Amazon Bedrock**, Converse and ConverseStream. Tested offline against recorded shapes; there is no AWS identity and no approved deployment, so it cannot be reached.

One fact the registry must carry: Microsoft documents that the GPT-5.6 models support Chat Completions and function tools together only with reasoning effort `none`.

### Which deployment answers

| Mode | First choice | Afterwards |
|---|---|---|
| `static` | the first eligible candidate in the profile's order | fallback |
| `rules` | the cheapest eligible candidate whose measured score is at least `min_score` | fallback |
| `cascade` | as `static`; the candidates have rising tiers | one step up, or fallback |

- **`gateway.reasons`** starts with the mode. Added are `escalated_schema` (the answer had the wrong form), `escalated_by_caller`, `fallback` and `downgrade`. `attempts` counts the calls.
- **If a step up does not help,** the first answer is returned, and `gateway.check` says what is wrong with it. It is paid, and the agent can judge it better than the gateway.
- **What the form check does not see:** schemas with regular expressions are not checked, because an expression from a caller could block the service. A `$ref` to an address is never fetched.
- **`limits.max_attempts`** is 1 in the lab, so there is no fallback until somebody raises it. `limits.attempt_seconds` keeps time for the next candidate; without it one slow model can use up the whole deadline.
- **Quota and circuit breaker.** A deployment is skipped while its registered quota is used up, after three failures in a row (30 seconds), or as long as the provider asks for in `Retry-After`. If that leaves nobody, the answer is `429` or `502` with `Retry-After`, not `422`.
- **Limits per caller** (`limits` in its manifest) and all counters are kept per replica. With three replicas a caller can reach its limit three times. They bound a mistake; they are not a budget.

Not there yet: the exact token count and the check of `max_cost_micro_usd` (G7), and latency as a rule, because nobody has measured it (G9).

## Sequences

Normal:

```mermaid
sequenceDiagram
    autonumber
    participant C as Agent
    participant M as Model Gateway
    participant A as A2A Gateway
    participant L as Ledger
    participant P as Provider
    C->>M: profile, messages, token, grant, key
    M->>M: token, schema, key not seen
    M->>A: grant still valid?
    A-->>M: yes: task, branch, user
    M->>M: filter, rank, count tokens
    M->>L: reserve input + full output
    L-->>M: ok
    M->>P: call with own identity
    P-->>M: answer, usage
    M->>L: settle
    M-->>C: answer, decision ID, reason codes
```

Step up, after an answer that breaks the request's own schema:

```mermaid
sequenceDiagram
    autonumber
    participant C as Agent
    participant M as Model Gateway
    participant P1 as Cheap deployment
    participant P2 as Stronger deployment
    C->>M: cascade profile
    M->>P1: attempt 1 (reserved, settled)
    P1-->>M: arguments do not match the schema
    M->>M: filters again: grant, policy, budget, time left
    M->>P2: attempt 2 (own reservation)
    P2-->>M: valid
    M-->>C: answer, reasons: escalated_schema
    Note over C,P2: No tool ran in between: tools belong to the agent.
```

Outage:

```mermaid
sequenceDiagram
    autonumber
    participant C as Agent
    participant M as Model Gateway
    participant P1 as Deployment A
    participant P2 as Deployment B
    C->>M: request
    M->>P1: attempt 1
    P1--xM: 429 or timeout
    M->>M: outcome unknown: reservation stays. Circuit counts.
    alt B is eligible and not weaker
        M->>P2: attempt 2
        P2-->>M: answer
        M-->>C: answer, reasons: fallback
    else nobody is
        M-->>C: 502 provider_unavailable, or 422 with reasons
    end
```

Refusal:

```mermaid
sequenceDiagram
    autonumber
    participant C as Agent
    participant M as Model Gateway
    participant A as A2A Gateway
    participant P as Provider
    C->>M: request with a grant
    M->>A: still valid?
    A-->>M: grant_revoked
    M-->>C: 403 grant_refused
    Note over M,P: Nothing was sent. The refusal is in the audit.
```

## Deployments in the lab

Read from the Azure account on 2026-12-30, without changing it. Retirement dates: [Microsoft's schedule](https://learn.microsoft.com/en-us/azure/foundry/openai/concepts/model-retirement-schedule), page of 2026-12-16. Limits: [models sold by Azure](https://learn.microsoft.com/en-us/azure/foundry/foundry-models/concepts/models-sold-directly-by-azure). Prices: [Azure retail price list](https://prices.azure.com/api/retail/prices), USD per million tokens, pay as you go, without any discount of the account.

| Deployment | Version | SKU | Input / cached / output | Retires | Proposed use |
| --- | --- | --- | --- | --- | --- |
| `gpt-4.1-mini` | 2025-04-14 | Standard (regional) | 0.44 / 0.11 / 1.76 | **2027-04-14** (deprecated) | `standard`: the model of both agents today |
| `gpt-5-nano` | 2025-08-07 | Data Zone Standard | 0.055 / 0.0055 / 0.44 | **2027-02-09** | `fast`, `pending` until evaluated |
| `gpt-5-mini` | 2025-08-07 | Global Standard | 0.25 / 0.025 / 2.00 | 2027-07-13 | `advanced`, `pending`; Global may process data in any region |
| `text-embedding-3-small` | 1 | Standard (regional) | 0.022 | 2028-02-09 | `embedding`, 1536 dimensions; no caller yet |

What follows from this:

- **Both cheap candidates retire within four months.** A replacement for `gpt-4.1-mini` has to be evaluated before 2027-04-14 with or without this gateway. Microsoft names `gpt-5-mini` for regional and `gpt-6-luna` for Data Zone and Global deployments.
- **`gpt-5-mini` is not a safe place for customer data as deployed.** With data class `internal` or above it is filtered out. A Data Zone deployment would solve that; creating one is a change in Azure and needs the owner.
- `gpt-4.1-mini`, `gpt-5-mini` and `text-embedding-3-small` are set to upgrade their version automatically. The version check on every answer turns such an upgrade into a blocked deployment, so this setting should be changed before the switch.

`modelgw drift lab-foundry=<resource ID of the account>` repeats this comparison with your own `az` sign-in and reading rights. On 2026-12-30 it found no difference, only the three automatic upgrades.

## Plan

Small pull requests, all against `main`, in this order. Each keeps the lab as it is until the last block.

| PR | Task | Contains | Needs | Accepted when | Rollback |
| --- | --- | --- | --- | --- | --- |
| G1 | M1 | this page, ADR 0018 to 0020, requirements | | owner merges | revert |
| G2 | M2 | `src/modelgw`: manifests, schemas, `validate`, lab and sample registry | G1 | bad, credential-like and made-up manifests are refused; a deployment stops being eligible when its evaluation or model ends; `a2agw` does not import `modelgw` | revert; nothing runs |
| G3 | M2 | database: migrations, apply, audit, suspend, generation, `drift` | G2 | on SQLite and PostgreSQL: applying twice changes nothing; two replicas see a suspension; an older release is not applied | drop the unused database |
| G4 | M3 | service: contract, identity, Azure adapter, static profiles, audit | G3 | foreign audience, unknown caller, missing user, endpoint in the body: no provider call. IDs and schemas unchanged | not deployed |
| G5 | M3 | streaming, cancellation, embeddings, Bedrock adapter (offline) | G4 | broken stream ends once, is never repeated; both adapters pass the same contract tests | not deployed |
| G6 | M4 | filters, rules, cascade, fallback, limits, circuit breaker | G4 | every filter has a test that proves no dispatch; same input, same choice; no quiet downgrade | profile back to `static` |
| G7 | M5 | grant check, tokenizer, ledger port with test double, unknown outcomes | G6 | revoked grant: no dispatch; two replicas race for the last money and one wins (test double on PostgreSQL); `required` without ledger refuses | `budget: measure` |
| G8 | M5 | agents use the gateway when `MODEL_GATEWAY_URL` is set | G5, G7 | all existing tests pass both ways; no double reservation; direct endpoint next to gateway stops the agent | unset the variable |
| G9 | M6 | labelled cases, harness (fixed, rules, cascade; semantic and adaptive offline), spans, metrics, dashboard | G6 | reproducible report, marked *simulated*; test that no content is exported | none needed |
| G10 | M7 | `scripts/e2e_model_gateway.py`, image, CI jobs, Terraform (off), runbook | G8, G9 | PAY-1042 with real processes and stand-in models, two users, all failure cases of the task; `terraform validate` in CI | switch stays off |

After G10, one step at a time, each with the owner's approval: evaluate with real models (paid calls), Terraform and access rights, rollout with the chat's summary first, then the payment-hold agent, then the chat, and last the removal of the agents' own right to the models.

**Outside this plan:** the shared budget ledger. G7 ends at its port, and the report says "integration pending" until the ledger exists.
