# A2A Gateway: Requirements Specification

| Field | Value |
| --- | --- |
| Document | `docs/requirements.md` |
| Version | 0.1.0 |
| Date | 2026-12-15 |
| Owner | Andrey |
| Status | Draft. Assumptions are marked **[A-nn]**, open questions **[Q-nn]** |
| Companion documents | `docs/architecture.md`, `docs/implementation-brief.md`, `docs/adr/` (this document is the source of the requirement IDs the others trace to) |
| Conceptual baseline | [A2A Gateway: architecture, governance and implementation](https://handsonazure.com/a2a-gateway-architecture-governance-implementation/) (2026-12-13). The article is a concept, not a tested specification; where it and this document differ, this document wins. |

---

## 1. Purpose and scope

### 1.1 Purpose

An enterprise **A2A Gateway**: a Python service between A2A clients (orchestrators and agents) and a governed fleet of A2A agents. It is the single control point for agent discovery, caller identity, authorization, task ownership, delegation limits, budgets, audit and telemetry for agent-to-agent traffic. It is the A2A counterpart of [MCP Gateway](https://github.com/net9876/mcp-gateway) and reuses its identity, policy, audit and telemetry patterns.

### 1.2 In scope

- A private **registry** of approved agents: owner, Agent Card pin, allowed callers, lifecycle state.
- **Discovery**: the gateway serves a rewritten Agent Card for every approved agent; callers never need the downstream address.
- **Authentication** of callers (Entra ID tokens) and **authorization** (default deny; allow-list in M1, OPA in M2).
- **Protocol compatibility**: A2A 1.0 and 0.3 on the inbound side from the first release, translated to whatever the downstream agent supports.
- **Task ownership and isolation**: a caller can only see, continue, cancel or subscribe to its own tasks and contexts.
- **Delegation controls**: depth, fan-out, loop detection, budgets and concurrency (M3).
- **Audit and telemetry**: one audit event per call, OpenTelemetry traces correlated with MCP Gateway.
- Deployment on **Azure** later (separate owner approval), portable design.

### 1.3 Out of scope (this release)

- Building business agents. The repository ships only test fixtures (`examples/`).
- LLM inference routing or token metering of model calls.
- A public agent registry or marketplace.
- gRPC binding (R2). HTTP+JSON was added in M5 (PROTO-006) [A-01].
- Push notifications (webhooks) to callers: an egress channel that needs its own controls; rejected with `PushNotificationNotSupportedError` until R2 [A-02].
- Any Azure deployment in M0 to M2.

## 2. Verified protocol baseline

Verified on 2026-12-15 against the specification at <https://a2a-protocol.org/latest/specification/>, the v1.0 change notes at <https://a2a-protocol.org/latest/whats-new-v1/> and the installed `a2a-sdk` 1.4.1 source.

| Item | A2A 1.0 | A2A 0.3 |
| --- | --- | --- |
| Version signal | `A2A-Version: 1.0` header | header absent or `0.3`; an empty header **means 0.3** |
| JSON-RPC methods | `SendMessage`, `SendStreamingMessage`, `GetTask`, `ListTasks`, `CancelTask`, `SubscribeToTask`, `Create/Get/List/DeleteTaskPushNotificationConfig`, `GetExtendedAgentCard` | `message/send`, `message/stream`, `tasks/get`, `tasks/cancel`, `tasks/resubscribe`, `tasks/pushNotificationConfig/*`, `agent/getAuthenticatedExtendedCard` |
| Agent Card endpoints | `supportedInterfaces[]` (`url`, `protocolBinding`, `protocolVersion`, `tenant`); first entry preferred | top-level `url`, `protocolVersion`, `preferredTransport`, `additionalInterfaces` |
| Well-known card path | `/.well-known/agent-card.json` | same |
| Enums | `TASK_STATE_COMPLETED`, `ROLE_USER` | `completed`, `user` |
| Polymorphism | member name (`text`, `url`, `data`, `raw`; `statusUpdate`, `artifactUpdate`) | `kind` discriminator |
| Card signatures | `signatures[]`: JWS over the JCS-canonical card (RFC 7515, RFC 8785) | same field |
| A2A errors | -32001 TaskNotFound … -32009 VersionNotSupported | -32001 … -32006 |

`a2a-sdk` 1.4.1 serves both versions on one JSON-RPC endpoint (`enable_v0_3_compat`), serves a card that carries both the 1.0 and the 0.3 fields, and its client picks a 0.3 or 1.0 transport from the downstream card. The gateway builds on that instead of writing its own translators (ADR 0001).

## 3. Actors

| Actor | Description |
| --- | --- |
| Caller | An orchestrator or agent that calls an agent through the gateway. Authenticated as an Entra application (app-only token) or as a user through a registered host (delegated token). |
| Downstream agent | An A2A server registered in the gateway. It sees the gateway as its only client. |
| Agent owner | Accountable person for a registered agent; approves its card pin and callers. |
| Platform operator | Runs the gateway, applies registry changes, uses the kill switch. |
| Auditor | Reads audit evidence. |

## 4. Functional requirements

Priority: **M** must (R1), **S** should (R1 if time allows), **C** could (R2).

### 4.1 Registry and discovery (REG)

| ID | Requirement | Prio |
| --- | --- | --- |
| REG-001 | Agents are registered by manifest (YAML in `registry/agents/`), validated against a JSON schema at startup and in CI. A manifest names alias, owner, downstream card URL, card pin, allowed callers, downstream credential, state. | M |
| REG-002 | Only agents in state `approved` are reachable. Every other state (`pending`, `suspended`, `retired`) answers like an unknown agent. | M |
| REG-003 | **Card pinning**: the gateway fetches the downstream card, canonicalises it (JCS, RFC 8785, `signatures` excluded) and compares its SHA-256 with the manifest pin. On mismatch the agent is unavailable (fail closed) and an audit event is written. | M |
| REG-004 | The gateway serves `GET /agents/{alias}/.well-known/agent-card.json`: the pinned card with `supportedInterfaces` rewritten to the gateway URL (JSON-RPC 1.0 and 0.3, HTTP+JSON 1.0), the 0.3 top-level fields derived from them, and `securitySchemes` replaced by the gateway's own. The downstream address never appears. | M |
| REG-005 | `GET /agents` lists the approved agents the caller is allowed to call (alias, name, description, skills). Requires authentication. The description and skills come from the last verified card (REG-009); listing makes no downstream request. | S |
| REG-006 | Card pin refresh with a CLI (`a2agw card pin <alias>`) that prints the new pin and a diff summary for the owner to approve. | S |
| REG-007 | Registry in PostgreSQL with approval workflow and audit of changes (as MCP Gateway M2). Approval is a reviewed, merged pull request to `registry/`; `a2agw manifest apply` loads it with state-transition checks and records every change (actor, before, after). Kill switch for agents and callers on every replica; admin API `/admin/v1` for registered callers with the `A2a.Admin` role (ADR 0002). | C |
| REG-008 | Verify card JWS `signatures` against keys the owner pinned in the manifest (`card_keys`, public JWKs; M5b, ADR 0011). With keys, a card needs a valid signature by one of them as well as the right pin, on every fetch; `a2agw pin` prints no pin for a card that fails. Keys named by the card itself (`jku`) are never used. | C |
| REG-009 | The registry keeps the last verified card of every approved agent, with its history, bound to the approved card settings (ADR 0014). Cards are checked again in the background, without waiting for a call. A card that no longer matches its pin or signature blocks the agent, for calls and in the listing, on every replica until the approved card is back or a new pin is approved. An unreachable agent is not treated as changed. | C |

### 4.2 Identity (IDN)

| ID | Requirement | Prio |
| --- | --- | --- |
| IDN-001 | Every call except `/healthz` and `/readyz` needs a bearer token. Entra ID v2 tokens: signature (RS256, JWKS with rotation), issuer, audience, expiry with leeway. Failure: HTTP 401 with `WWW-Authenticate`, no detail on the reason. | M |
| IDN-002 | Caller kinds as in MCP Gateway ADR 0016: `agent` (app-only token, `azp` registered as a caller) and `user` (delegated token from a registered host, `scp` contains the gateway scope). `agent_for_user` (a registered application with a user token) since ADR 0015. | M |
| IDN-003 | The caller's token is **never** forwarded downstream. The gateway uses a destination-specific credential per agent (none, static bearer from an environment variable in the lab, Entra client credentials / managed identity in Azure). | M |
| IDN-004 | Tokens never appear in logs, audit events, policy input or error messages. | M |
| IDN-005 | A local development issuer (RSA key generated by `scripts/dev_token.py`) is accepted only when configured; it is never the default. | M |
| IDN-006 | For an agent that acts for users, the gateway exchanges the user's token at Entra for one with that agent as audience and adds signed limits (tenant, user, agent, caller, chain, tools, expiry). Access needs the caller and the user to be allowed. An app-only caller is refused, and a failed exchange refuses the call (ADR 0015). | S |
| IDN-007 | An agent may call another agent for its user only with its own exchanged token **and** the grant and chain it was given for that task. It can start nothing and never falls back to itself (ADR 0016). | M |

### 4.3 Authorization (AUZ)

| ID | Requirement | Prio |
| --- | --- | --- |
| AUZ-001 | Default deny. A caller may call an agent only if the manifest allows its client ID (`allowed_callers`, IDs by environment variable name) or one of its app roles (`allowed_roles`). A denied call answers exactly like an unknown agent (HTTP 404 on both the card and the RPC endpoint), so existence is not disclosed. | M |
| AUZ-002 | Per-skill authorization. Open: A2A has no standard field that names the skill a message is for, so there is nothing reliable to enforce yet; see [Q-03]. | S |
| AUZ-003 | Decisions in OPA (`policies/a2agw`), same pattern and fail-closed rule as MCP Gateway: no answer means deny, answered with 503 `policy_unavailable`. Without `A2AGW_OPA_URL` an in-process allow-list with the same rules and policy IDs decides; a parity test keeps them equal. | M (M2b) |
| AUZ-004 | Free-form task text never grants anything. For a task under a policy (AUZ-005) the user's own words are checked against the requested resource, and can only stop the request. | M |
| AUZ-005 | A task across agents starts only under a versioned, reviewed task policy (default deny) that fixes initiators, resource, permissions, paths, tools with arguments, and budget. Unclear requests are asked back; protected ones need a verified approval (ADR 0016). | M |
| AUZ-006 | Grants shrink at every hop and name one holder and one audience. They can be revoked by task or branch at once in both gateways, and share one budget across branches and replicas. No database, no call (ADR 0016). | M |

### 4.4 Protocol (PROTO)

| ID | Requirement | Prio |
| --- | --- | --- |
| PROTO-001 | Inbound A2A 1.0 and 0.3 over JSON-RPC on the same endpoint `POST /agents/{alias}`; the version comes from `A2A-Version` (absent = 0.3). Other versions: `VersionNotSupportedError`. | M |
| PROTO-002 | Outbound version chosen from the downstream card: 1.0 if offered, else 0.3. Any inbound version works with any downstream version. | M |
| PROTO-003 | Supported methods: send, streaming send (SSE), get task, cancel task, subscribe to task. `ListTasks` is answered from the gateway's ownership store, never from the agent's own list (which holds every caller's tasks): pages come from the store, each task is read with `GetTask`, status and timestamp filters apply after the read (M2a). Push notification methods, and a push configuration inside a send: `PushNotificationNotSupportedError`. Extended card: `ExtendedAgentCardNotConfiguredError`. | M |
| PROTO-004 | Downstream errors keep their A2A error code; transport failures become `InternalError` with a generic message. | M |
| PROTO-005 | Request size limit (default 1 MiB) and downstream timeouts (connect 5 s, request 60 s, stream idle 300 s), all configurable. | S |
| PROTO-006 | HTTP+JSON binding of A2A 1.0 (M5a, ADR 0010): callers use `/agents/{alias}/message:send` and the other paths of the specification, with the same checks, limits and audit as JSON-RPC. An agent that offers no JSON-RPC is called over HTTP+JSON 1.0. The 0.3 form of the binding and gRPC are not offered. | C |

### 4.5 Tasks and contexts (TSK)

| ID | Requirement | Prio |
| --- | --- | --- |
| TSK-001 | The gateway records the owner (caller principal) and agent alias of every task and context ID it sees in a response. | M |
| TSK-002 | `GetTask`, `CancelTask`, `SubscribeToTask` on a task the caller does not own, or that belongs to another alias, return `TaskNotFoundError` (no disclosure). | M |
| TSK-003 | A message that names a `taskId` or `contextId` owned by another caller is rejected with `TaskNotFoundError` before it reaches the agent. | M |
| TSK-004 | Ownership store behind a port: in memory (M1), PostgreSQL (M2), with retention. | M |
| TSK-005 | `ListTasks` returns only the caller's tasks for that alias. | S (M2) |

### 4.6 Delegation, budgets, concurrency (DLG, BUD)

| ID | Requirement | Prio |
| --- | --- | --- |
| DLG-001 | A delegation chain header (`A2A-Gateway-Chain`, signed by the gateway) carries depth and the aliases already on the path; the gateway rejects depth above the limit (default 4) and loops (alias already on the path). | M (M3) |
| DLG-002 | Fan-out limit per root task (default 16 concurrent child calls). | M (M3) |
| DLG-003 | Agents marked `requires_grant` are reachable, visible and readable only under a task grant whose path leads to them (ADR 0016). | M |
| BUD-001 | Per caller and per agent: requests per minute, concurrent tasks, and a per-root-task call budget, enforced atomically with the shared admission store pattern from MCP Gateway (ADR 0011 there). | M (M3) |
| BUD-002 | Exceeded limits answer HTTP 429 with `Retry-After` and are audited. | M (M3) |

### 4.7 Audit and observability (AUD, OBS)

| ID | Requirement | Prio |
| --- | --- | --- |
| AUD-001 | One audit event per call: time, request ID, caller (kind, client ID, user OID if any), alias, method, inbound and outbound protocol version, task and context ID, decision and reason code, outcome, duration. No message content, no tokens. | M |
| AUD-002 | Audit events go to a dedicated logger as JSON lines. With a database (M2c), every line is also appended to a hash chain in PostgreSQL (append-only trigger, chain head printed to the log stream after each batch), verified with `a2agw audit verify` and exported daily as write-once segments plus manifests (`a2agw audit export`, `verify-export`). Export target: local directory now, immutable blob container in M4. | M |
| OBS-001 | OpenTelemetry spans for the inbound call and the downstream call; W3C `traceparent` passed downstream so traces join with MCP Gateway traces. | M (M3) |
| OBS-002 | `/healthz` (process) and `/readyz` (registry loaded, at least one approved agent pinned). | M |

### 4.8 Security (SEC)

| ID | Requirement | Prio |
| --- | --- | --- |
| SEC-001 | The gateway never forwards caller `Authorization`, cookies or `A2A-Gateway-*` headers downstream. | M |
| SEC-002 | Downstream URLs come only from manifests; a card that points its interfaces at another host is used only through the manifest URL host (no card-driven SSRF). | M |
| SEC-003 | Egress allow-list per agent (host of the manifest URL). | M |
| SEC-004 | Every R1 SEC requirement has a negative test; `tests/test_security.py` fails CI when a due SEC requirement has no test marked `@pytest.mark.req`, or a test marks an ID this document does not define (M2d). | M (M2) |
| SEC-005 | DLP on message content (secrets, PAN) reusing MCP Gateway's DLP rules (M5c, ADR 0012): a request with a match is refused before the agent sees it, matches in a response are redacted. Defaults per deployment, overridable per agent in the manifest. Audit names rules and places, never values. | C |

### 4.9 Protected operations (GRT, RCP, REV, TRC)

Design: ADR 0009. GRT-001 and GRT-002 are in the gateway. The others are shown in the local refund demo (`examples/refund_demo/`); no real payment system is involved.

| ID | Requirement | Prio |
| --- | --- | --- |
| GRT-001 | A trusted issuer signs a human approval: single-use ID, action, payment, customer, amount limit in minor units, currency, reason, audience, delegate, chain root, issue time and expiry. A delegate may sign a child grant linked to its parent that only lowers the limit or shortens the expiry. | S |
| GRT-002 | An agent with a `protected` section in its manifest gets a message only with a valid approval and grants for exactly that operation, on the approved delegation chain, within the manifest's own limits. The gateway signs every such decision. Without trusted keys it refuses. Other agents are not affected. | S |
| GRT-003 | The service that executes the operation verifies approval, grants and the gateway's decision itself, and uses an approval at most once across child grants, retries, parallel requests and replicas. | S |
| RCP-001 | Only the executing service issues an execution receipt, signed and backed by its ledger, and separate from the decision to allow. An unconfirmed outcome is `unknown` until it is reconciled, and is never repeated. | S |
| REV-001 | A valid request with incomplete evidence is held without side effects. A signed-in reviewer other than the approver supplies evidence or rejects; everything is verified again before it runs. A hard denial cannot be reviewed. | S |
| TRC-001 | A read-only viewer shows one trace to an auditor: who asked, who approved, limits, agents really reached, decisions, and the ledger's answer about the money. Missing evidence is shown as unknown. | S |

### 4.10 Context of the agents (CTX)

Design: ADR 0017, `docs/context.md`. For agents in this repository that call a model, not for the gateway.

| ID | Requirement | Prio |
| --- | --- | --- |
| CTX-001 | Every model request is assembled by the Context Builder under a versioned policy file. The same input gives the same request. Without a valid policy there is no model call. | S |
| CTX-002 | Only evidence and tool result fields named in the policy reach a model. Others are left out and counted, never logged. | S |
| CTX-003 | Mandatory items (rules, current request, open question, tool results of the running task) go in whole or the call fails with `context_overflow`; only the agent list and an open question have a short form. Nothing is cut inside an item; a tool call and its result stay together. | S |
| CTX-004 | The result of a task under a grant never enters a later model request or another agent's task. Only the task type and the resource the user named do. | S |
| CTX-005 | State that survives a restart is scoped to tenant and user, versioned, deletable and expires. It holds no tokens, and results of authorized tasks only as references. Long-term memory is separate and holds only what the user asked to keep. | S |
| CTX-006 | Every model call, summaries included, reserves and settles through one budget connection. If the policy demands a budget and none is connected, there is no model call. | S |
| CTX-008 | A model-written summary is used only after a check by code, never replaces the user's own IDs, corrections and limits, never contains results of authorized tasks, and never grants anything. | S |
| CTX-007 | Sizes per section, omissions and failures are measured without content and without IDs in metric labels. | S |

### 4.11 Model Gateway (MGW)

Design: ADR 0018 to 0020, `docs/model-gateway.md`. A service of its own next to the A2A Gateway. Planned, not built.

| ID | Requirement | Prio |
| --- | --- | --- |
| MGW-001 | Agents name a profile. Deployments, endpoints and credentials cannot be named in a request and are not told to callers. | S |
| MGW-002 | Every request is authenticated for the Model Gateway's own audience. A caller that acts for users is refused without a user. User, task, branch and grant come only from verified tokens. | S |
| MGW-003 | A versioned contract with typed errors; unknown fields are refused. Tool definitions, calls, IDs and results pass unchanged; the service never runs a tool. | S |
| MGW-004 | No message content, tool arguments or tokens in logs, audit, spans, metrics or errors. | S |
| MGW-005 | Fail closed: without a registry, an answer about a presented grant, or a required budget, no provider is called. | S |
| MGW-006 | In gateway mode an agent has no other path to a model. | S |
| MGW-010 | Models, prices, deployments and profiles are separate, versioned, schema-checked manifests. Approval is a merged pull request. No credentials or addresses in them. | S |
| MGW-011 | Applying the registry is atomic, idempotent, ordered by release and audited with before and after. | S |
| MGW-012 | Only `approved` deployments with a valid evaluation, before the model's retirement, are eligible. | S |
| MGW-013 | A deployment, model, profile or caller can be suspended at once on all replicas. | S |
| MGW-014 | A model or version other than the registered one is detected and blocks the deployment. Health never approves anything. | S |
| MGW-015 | An embedding profile pins model, version and dimensions; a change is a new vector space. | S |
| MGW-020 | Candidates are filtered by caller, task, data class, residency, state, capability, context size, quota, health and budget before ranking. The same input and state give the same choice, with reason codes. | S |
| MGW-021 | Every attempt is checked again. Attempts, time and cost per request are bounded. | S |
| MGW-022 | A quality step up and a provider fallback are separate and counted apart. A weaker model is never used without the profile allowing it and the answer saying so. | S |
| MGW-023 | Nothing is sent again after the first byte of a stream, or for an `Idempotency-Key` seen before. | S |
| MGW-024 | No eligible deployment gives a typed refusal. | S |
| MGW-025 | Each attempt reserves its highest possible cost before the call and settles once. An unknown outcome counts as fully spent. Only the gateway charges. | S |
| MGW-026 | The real request is counted with the model's tokenizer. It is never cut; `context_overflow` names the limit. | S |
| MGW-027 | Routing by meaning or by learning runs only in offline evaluation. | S |

## 5. Non-functional requirements

| ID | Requirement | Prio |
| --- | --- | --- |
| NFR-PERF-001 | Gateway overhead p95 under 20 ms for a non-streaming call in the lab (excluding the agent). Measured locally and in CI, not in the lab: `docs/load-test.md`. | S |
| NFR-SEC-001 | Images signed (cosign keyless) and deployed by digest, as MCP Gateway. | M (M4) |
| NFR-PORT-001 | Nothing deployment-specific in `src/`: tenant, audience, hostnames come from configuration. | M |
| NFR-PUB-001 | The repository is publish-safe at every commit (no secrets, tenant/subscription/object GUIDs, emails, internal hostnames); CI runs gitleaks with a GUID rule. | M |
| NFR-TEST-001 | Offline test suite runs without network: gateway and fixture agents in one process over ASGI. | M |

## 6. Acceptance criteria (R1)

1. A 0.3 client and a 1.0 client each complete send, get and cancel through the gateway against a 1.0 agent and against a 0.3-only agent (4 combinations), streaming included. (PROTO-001/002/003)
2. Unauthenticated, wrong-audience, expired and unknown-caller tokens are rejected with 401; a valid caller not on the allow-list gets the same answer as for an unknown agent. (IDN-001/002, AUZ-001)
3. Caller B cannot get, cancel, subscribe to or continue caller A's task or context. (TSK-002/003)
4. A downstream card that changes after pinning makes the agent unavailable and writes an audit event. (REG-003)
5. The downstream agent never receives the caller's token; it receives only the gateway's credential. (IDN-003, SEC-001)
6. Every call produces exactly one audit event with the fields of AUD-001 and no token or message content. (AUD-001, IDN-004)
7. Delegation depth, loop and fan-out limits and budgets reject with the documented codes (M3).

## 7. Assumptions and open questions

- **[A-01]** JSON-RPC was the only binding until M5; HTTP+JSON 1.0 was added then (ADR 0010).
- **[A-02]** Push notifications are out of R1.
- **[A-03]** Azure lab, when approved, follows MCP Gateway's boundaries (`rg-minibank-lab`, separate state key, owner-approved applies).
- **[Q-01]** Should user-delegated calls (`agent_for_user`, on-behalf-of) be in R1 or R2? Answered 2026-12-27: built after R1, for one agent, off by default (ADR 0015).
- **[Q-03]** Per-skill authorization (AUZ-002): trust a skill ID in message metadata (a convention between our callers), or wait for the protocol to define one? Proposed: wait. Checked at M5 (2026-12-22): in A2A 1.0.1, the latest release, a message still cannot name a skill, so the proposal stands.
- **[Q-02]** Which real agents to onboard first after the fixtures (MiniBank agents, Foundry agents from the AI-500 lab)? Decided 2026-12-19: a new payment-hold analyst using MiniBank tools through MCP Gateway (ADR 0007).
