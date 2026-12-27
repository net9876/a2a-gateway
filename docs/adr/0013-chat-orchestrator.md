# ADR 0013: Chat orchestrator that finds agents through the gateway

- Status: accepted for the code; the Azure deployment waits for the owner's approval
- Date: 2026-12-27
- Requirements: REG-005, IDN-003, IDN-004, AUZ-001, PROTO-005, OBS-001, NFR-SEC-001

## Context

Every caller in the lab so far is a script that knows the alias it wants. The point of a gateway
in front of many agents is a caller that does not: it asks the gateway what it may call and
chooses. The lab needs such a caller, with a page a person can use.

## Decision

A new application, **`agents/chat_orchestrator`**: a chat page and an orchestrator in one
container. It is a client of the gateway like any other. Nothing in `src/a2agw` changes, it does
not import `a2agw`, and it has its own image and dependency group. How to run and test it:
`docs/chat-orchestrator.md`.

- **Discovery on every turn.** `GET /agents` as the orchestrator's own identity. A renamed, new or
  blocked agent counts from the next message, without a redeploy. No card is fetched per agent.
- **The model chooses, code checks.** The model must call one function: `delegate` (alias, task),
  `ask_user`, `no_agent`, or `continue_task` when an agent has asked something. The alias must be
  in the list just read, and every number in the task must have been written in the conversation.
  A wrong choice goes back to the model once, then the turn fails. There are no keywords or
  aliases in the code. No function takes an address: calls go only below `A2A_GATEWAY_URL`.
- **The agent's answer is shown as it came,** with its evidence. No second model call rewrites it,
  so the chat cannot add facts to it, and it costs one short model call per turn.
- **Send once.** `SendMessage` with `returnImmediately`, then `GetTask` until the task stops or 210
  seconds pass. A message is repeated automatically only when the gateway says it did not pass it
  on. After a timeout the retry button reads the same task; when it is not known whether the agent
  ran, the page says so and the user decides.
- **The turn runs in the background and the page polls,** so a cold start of several apps never
  meets the 240-second limit of Container Apps ingress.
- **Two identities.**
  - The *application*: a managed identity with the app role `A2a.Agents`, `Cognitive Services
    OpenAI User` on one account and AcrPull. It is the gateway caller `lab-chat-orchestrator`,
    allowed on `payment-hold` only.
  - The *user*: signs in to a separate Entra app that gives access to nothing but the page. Only
    assigned users can. That app has no secret; it trusts the managed identity (federated
    credential). The user's token stays in the server's sign-in step and is never sent on.
- **Off by default** (`chat_enabled = false`): it is a public address that spends model tokens.

## Consequences

- The gateway's audit shows the application, not the person. The chat's log has the same trace ID,
  the alias and the outcome, without any text. Acting *for* a user needs on-behalf-of in both
  gateways ([Q-01]).
- Everyone who may sign in can ask about any payment the agent can read. Fine for mock data.
- Sessions and chats are in memory: one replica at most, and they are gone when the app scales to
  zero or restarts. While a page is polling, the app stays up. Durable history needs a store.
- The model reads names and descriptions of agents, and answers of agents in earlier turns. Text in
  them can influence which allowed agent it picks and how it words a task. It cannot reach another
  agent, another address or a number nobody wrote. An agent that can change things needs the
  gateway's protected operations (ADR 0009) before this caller is allowed on it.
- Limits per user (60 turns an hour) and per app (4 turns at once) bound the cost.
- Cost: one more Container App that scales to zero, one image, and one short model call per turn
  on top of what the chosen agent spends.
