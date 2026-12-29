# ADR 0017: Each agent builds its own context, from a policy, before every model call

Date: 2026-12-29. Status: **proposed**. Points 5 to 8 wait for the owner's decision; points 1 to 4 do not depend on it. Requirements: CTX-001 to CTX-007, IDN-004, AUZ-004, AUZ-006. Extends ADR 0013, 0015 and 0016. Counterpart: MCP Gateway ADR 0020.

## Context

A model sees whatever its program puts in the request. Today that is decided in two places, by hand:

| Model call | What goes in | Limit today |
| --- | --- | --- |
| Chat, `Planner.decide`, 1 or 2 per turn | rules, agent list, open question, last 12 messages with their evidence | 1,500 characters per message, cut anywhere |
| Payment-hold agent, `Analyst._loop`, up to 5 per task | rules, payment ID, question, every tool result in full | question 2,000 characters; tool results only by the MCP Gateway (4 MB) |

Nothing else calls a model: not the two gateways, and not the three specialists of ADR 0016.

Three things are wrong with it.

- **An authorized result outlives its authorization.** The answer of a task under a grant stays in the chat's history. It is sent to the model on later turns, and the model may write it into a task for another agent, after the grant has expired or was revoked.
- **Text is cut anywhere.** Evidence stands at the end of a message, so it is the first thing lost. A sentence can lose its "not".
- **A new field in a tool's answer reaches the model unseen.** Nobody has to allow it.

Size is not a problem. The chat's history is at most 18,000 characters, about 4,500 tokens; a policy document in the lab has about 500 bytes.

## Decision

1. **A small library, `agents/agent_context`,** copied into the image of each agent that calls a model. It has no network, no clock and no model: the same input gives the same request. It does not import `a2agw`.
2. **A policy file per use,** versioned and reviewed in Git: the size of the window, room kept for the answer, a limit per section, and the fields of evidence and tool results that a model may see. A field that is not listed is left out. No policy, no model call.
3. **Whole pieces only.** An item goes in whole, in a short form written by code, or not at all, and a note says how much is missing. A tool call and its result are one item. Rules, the current request, an open question and tool results of the running task are mandatory: if they do not fit, the call fails with `context_overflow`. Two of them have a short form, so that nobody else can block the chat with long texts: the agent list without skills, and an open question without its text.
4. **Results of an authorized task never enter a later request.** The chat's model learns only that a task of some type ran for some resource, both of which the user wrote. The user still sees the answer on the page. A question about its content starts a new task, with a new check. So there is no cached copy that a revocation would have to reach.
5. *(for the owner)* **No model writes summaries.** Old text is dropped or replaced by facts that code has kept. A summary would be a second paid call and one more text that can be wrong or carry injected instructions.
6. *(for the owner)* **Saved state is small.** After a restart the chat needs the user's own requests and corrections, resource IDs, status and references. It does not need agent answers or tool results, so they are not saved. An own database on the existing server, 24 hours, rows owned by tenant and user. This changes ADR 0013: a chat then belongs to a user, not to one browser session.
7. *(for the owner)* **No long-term memory.** Nothing in the lab uses it. The rules for it are in `docs/context.md`; there is no code and no table.
8. *(for the owner)* **The shared budget is connected later.** Every model call will pass one adapter that reserves and settles. Until the ledger exists the adapter only measures, and says so. There is no second ledger here.

### Who owns what

| Part | Owner | Does not do |
| --- | --- | --- |
| Agent (chat, payment-hold) | its rules, its items, its policy file | trust another agent's context |
| `agent_context` | selection, sizes, field lists | authorization, storage, network |
| A2A Gateway | grants, paths, who may call whom | build or read prompts |
| MCP Gateway | which tools, arguments and fields leave a server (its ADR 0020) | know what a prompt is |

## Alternatives

- **Send the full history.** Simplest, and the window would allow it. It is also the way every old result reaches every later call.
- **A central context service.** One place for policy and storage. It would also hold the content of all agents and users, be a new hop before every model call, and need its own authorization for each read. For two callers that is more risk than use. The library has no state, so it can move behind an endpoint later: when agents in other languages need it, or when more than one team owns policies.
- **Let the gateways filter prompts.** They do not see them. A model call goes from the agent straight to the model.

## Consequences and limits

- A follow-up such as "which signals were those?" after a review runs a new review instead of answering from memory. Slower, but checked.
- Sizes are estimated from bytes, on the careful side, without a tokenizer. The report has the estimate; the provider's own count comes back with the answer.
- What a model may see is limited. What it says about it is not: the checks on its choices in ADR 0013 and 0016 stay.
- The user's own words are always sent as written. If a user types a secret, the gateway's DLP stops it on the way to an agent, not on the way to the chat's model.
- Cost: none in Azure for points 1 to 5. Fewer input tokens, but the difference is small at this size.
- Rollback: the previous image. There is no switch to go back to unfiltered history.
