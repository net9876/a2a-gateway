# ADR 0017: Each agent builds its own context, from a policy, before every model call

Date: 2026-12-29. Status: **proposed**. Points 5 to 8 were first proposed as "leave out". The owner set the scope on 2026-12-29: this repository is a template for enterprise architectures, so a small lab is no reason to leave a capability out. They are built, and switched by policy. Requirements: CTX-001 to CTX-007, IDN-004, AUZ-004, AUZ-006. Extends ADR 0013, 0015 and 0016. Counterpart: MCP Gateway ADR 0020.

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

Size is not a problem in the lab today. It will be in the systems this is a template for, with long chats and large documents.

In the lab: The chat's history is at most 18,000 characters, about 4,500 tokens; a policy document in the lab has about 500 bytes.

## Decision

1. **A small library, `agents/agent_context`,** copied into the image of each agent that calls a model. It has no network, no clock and no model: the same input gives the same request. It does not import `a2agw`.
2. **A policy file per use,** versioned and reviewed in Git: the size of the window, room kept for the answer, a limit per section, and the fields of evidence and tool results that a model may see. A field that is not listed is left out. No policy, no model call.
3. **Whole pieces only.** An item goes in whole, in a short form written by code, or not at all, and a note says how much is missing. A tool call and its result are one item. Rules, the current request, an open question and tool results of the running task are mandatory: if they do not fit, the call fails with `context_overflow`. Two of them have a short form, so that nobody else can block the chat with long texts: the agent list without skills, and an open question without its text.
4. **Results of an authorized task never enter a later request.** The chat's model learns only that a task of some type ran for some resource, both of which the user wrote. The user still sees the answer on the page. A question about its content starts a new task, with a new check. So there is no cached copy that a revocation would have to reach.
5. **Long history can be summarized by a model** (`compaction` in the policy, off by default). Only text that no longer fits is summarized, in a call with its own policy, limit and budget reservation. Code keeps the user's messages with IDs, numbers, corrections and limits word for word next to it. Code also checks the summary: size, and no number or ID that its source does not have. A failed check or call means no summary, and the rules of point 3 apply. A summary is data: its numbers do not count as something the user wrote, so it cannot start a task or grant anything. Results of authorized tasks never reach the summarizer.
6. **State can survive a restart** (off without a database). Goal, limits, open and finished work, and references, apart from summaries; rows owned by tenant and user, with a version for concurrent writers, an expiry set by policy, and deletion. The result of an authorized task is saved as a reference only: reading it again needs a new check. This changes ADR 0013: a chat then belongs to a user, not to one browser session.
7. **Long-term memory is a separate store** (off by default). It holds only what the user explicitly asks to keep; each entry has its source, date, sensitivity and expiry, and the user can read and delete it. Never a payment, a permission or an approval. An entry is data to the model, never a rule.
8. **Every model call passes one budget connection,** summaries included: reserve before, settle after, and an unknown use counts as the full reservation. The shared ledger is another task. Until it exists the connection only measures, and a policy that demands a budget does not start without one. There is no second ledger here.

### Who owns what

| Part | Owner | Does not do |
| --- | --- | --- |
| Agent (chat, payment-hold) | its rules, its items, its policy file | trust another agent's context |
| `agent_context` | selection, sizes, field lists | authorization, storage, network |
| A2A Gateway | grants, paths, who may call whom | build or read prompts |
| MCP Gateway | which tools, arguments and fields leave a server (its ADR 0020) | know what a prompt is |

## Alternatives

- **Send the full history.** Simplest, and the window would allow it. It is also the way every old result reaches every later call.
- **A central context service.** One place for policy and storage. It would also hold the content of all agents and users, be a new hop before every model call, and need its own authorization for each read. That is more risk than use as a first step. The library has no state, so it can move behind an endpoint later: when agents in other languages need it, or when more than one team owns policies.
- **Let the gateways filter prompts.** They do not see them. A model call goes from the agent straight to the model.

## Consequences and limits

- A follow-up such as "which signals were those?" after a review runs a new review instead of answering from memory. Slower, but checked.
- Sizes are estimated from bytes, on the careful side, without a tokenizer. The report has the estimate; the provider's own count comes back with the answer.
- What a model may see is limited. What it says about it is not: the checks on its choices in ADR 0013 and 0016 stay.
- The user's own words are always sent as written. If a user types a secret, the gateway's DLP stops it on the way to an agent, not on the way to the chat's model.
- Cost: points 1 to 4 add none in Azure. A summary is one more paid model call when history no longer fits. Storage uses a database on the existing server.
- Rollback: the previous image. There is no switch to go back to unfiltered history.
