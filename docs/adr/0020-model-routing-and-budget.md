# ADR 0020: Rules choose the model, every attempt is checked again, and one ledger pays

Date: 2026-12-30. Status: proposed (accepted when this pull request is merged). Requirements: MGW-020 to MGW-027, CTX-003, CTX-006, BUD-001. Part of ADR 0018.

## Context

Choosing a model can save money and can do harm: data may go to a region it must not reach, a weak model may answer silently in place of a strong one, a retry may be paid twice.

## Decision

1. **First filter, then rank.** A candidate is out if any of these fails, each with a reason code: caller and task allowed, data class, residency, state and evaluation, retirement, price current, capabilities the request uses, context fits, quota, circuit closed, budget. What is left is ranked by the profile's rule. Equal rank: the order in the profile, then the name. The same input and the same state give the same choice.
2. **The data class comes from the caller's manifest,** as the highest class it handles. A request may raise it, never lower it.
3. **Three modes per profile:** `static` (first eligible candidate), `rules` (rank by measured quality, cost, latency), `cascade` (a cheap one first, then at most one step up). The lab starts with `static`.
4. **A step up and a fallback are different things** and are counted apart.
   - *Step up*: the answer arrived and is not good enough. The gateway checks only what it can know: exactly the tool calls the request allows, arguments valid against the tool's schema, or text valid against the response schema. An agent that finds its own rule broken (a payment number nobody wrote) asks again with `escalate_from: <decision ID>`. It names no model.
   - *Fallback*: no usable answer arrived (429, timeout, 5xx). Only to a candidate at the same quality level or above. A lower one is used only if the profile says `allow_downgrade`, and the answer says so.
5. **Every attempt passes all filters again** with the state of that moment, and makes its own reservation. Attempts, time and money are bounded per request.
6. **Nothing is repeated after the first byte of a stream.** A broken stream ends with an error event. `cascade` therefore answers only requests without streaming.
7. **Retries belong to the gateway.** Agents in gateway mode set their client's retries to 0. Every request has an `Idempotency-Key`. A key seen before is answered `409 already_dispatched`: the first answer was not stored, so it cannot be given again, and a second call would be paid again.
8. **No eligible candidate is an answer:** `422 no_eligible_deployment` with the reason codes, never a quiet substitute.
9. **Reserve, call, settle, at one ledger.** Per attempt: the counted input plus the full output limit, reasoning included, at the deployment's price. Settled with the provider's usage. If the outcome is unknown (timeout, disconnect, crash), the whole reservation stays spent until it is reconciled. The gateway is the only one that charges: `agent_context` in gateway mode measures and does not reserve.
10. **The ledger is not built here.** It is Collab task `01MB13VWQG526K2PEB3KP3WFQZ`. On 2026-12-30 neither repository has a ledger, a branch or an ADR for it, only the `Budget` protocol of ADR 0017. So this service defines the port it needs (`reserve`, `settle`, `release`, scopes, fixed-point money), and the tests bring a stand-in on SQLite and PostgreSQL. A profile with `budget: required` refuses every call until a real ledger is connected.
11. **The context is negotiated.** `GET /v1/models` gives the input and output limits of the smallest eligible candidate, so an agent builds within them. The gateway counts the real request with the model's tokenizer. If it does not fit it answers `context_overflow` with the limit; it never cuts. The agent may rebuild once.
12. **Semantic and adaptive routing are offline experiments** in the evaluation harness. No setting turns them on for live calls.

## Alternatives

- **Let a model choose the model.** One more call and one more thing to be wrong, and the choice cannot be explained.
- **Return the stored first answer for a repeated key.** Friendlier, but the service would have to keep content.
- **A small ledger here until the shared one exists.** Two sources of truth about the same money. The task forbids it, rightly.
- **Release a reservation after a timeout.** The provider may still bill it. The limit would then be passed exactly when things go wrong.

## Limits

- **Until the shared ledger exists there is no hard spending limit.** Rate and concurrency limits per caller, the output limit and the number of attempts bound a mistake; they are not a budget.
- **The first selection has no task yet.** The user has not asked for anything a grant could name. Until the ledger has an identity for that work it can be charged only to the user and the application.
- **A schema check is not a quality check.** A well-formed wrong answer is not stepped up.
- **A crash between call and settlement** leaves money marked as spent. Reconciling needs provider usage data, which has no per-request detail in the lab; so such entries are closed at the full reservation.
