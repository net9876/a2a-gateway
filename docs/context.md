# Context of the agents

What a model gets to see, who decides it, and what is kept. Decision: [ADR 0017](adr/0017-context-for-agents.md) (proposed). This page marks what is only designed.

Built: the library `agents/agent_context`, its use in the chat and the payment-hold agent, and the policy files in `agents/agent_context/policies/`. Designed only: everything marked so below, the measurements and the budget adapter.

## A policy file

```json
{
  "schema": "context-policy/1",
  "name": "payment-hold",
  "version": 1,
  "window_tokens": 16000,
  "output_tokens": 600,
  "sections": {"rules": 1000, "tools": 1000, "request": 6500, "tool_results": 8000},
  "fields": {"get_payment": ["payment_id", "status", "reason"]}
}
```

A change needs a new `version` and a review. A new field of a tool stays invisible to the model until it is listed. Nested values never pass. Sizes are estimates, at two bytes per token.

## Boundaries

```mermaid
flowchart LR
    U[User's browser] -->|1 own words| C
    subgraph chat[Chat app]
        C[Dialogue] --> CB[Context Builder]
    end
    CB -->|2 selected items| M1[(Model)]
    C -->|3 task text, grant| G[A2A Gateway]
    G -->|4 same text, new grants| P
    subgraph agent[Payment-hold agent]
        P[Analyst] --> PB[Context Builder]
    end
    PB -->|5 selected items| M2[(Model)]
    P -->|6 one tool, fixed argument| MG[MCP Gateway]
    MG -->|7 result| P
    MG --> S[(MiniBank servers)]
    G -->|8 text and named fields| X[Specialists, no model]
    X --> MG
```

| # | Crosses the boundary | Checked by |
| --- | --- | --- |
| 1 | the user's text, up to 2,000 characters | chat: session, size, turn limit |
| 2, 5 | what the policy file selects | Context Builder |
| 3 | a task text; its numbers must have been written in the conversation | planner; for guarded agents the gateway, on the user's own words |
| 4, 8 | the text, plus `payment_id` and `reason_code` between specialists | A2A Gateway: path, permissions, budget, DLP |
| 6 | one tool with the payment the user named | agent, then MCP Gateway: grant, role, arguments |
| 7 | the tool's result | MCP Gateway: size, DLP, ownership at the server |

## IDs

An ID says which thing is meant. It never says who may have it.

| ID | Made by | Lives | Names |
| --- | --- | --- | --- |
| Session | chat, random cookie | 8 hours or the user's token, if shorter | a signed-in browser |
| Conversation | chat | with the session (designed: 24 hours) | one chat |
| A2A `contextId` | agent | in the agent's memory | related tasks at one agent |
| A2A `taskId` | agent | in the agent's memory | one piece of work at one agent |
| Root grant | A2A Gateway database | minutes | one authorized business task |
| Grant | A2A Gateway database | minutes | one branch, one holder |
| Trace ID | chat, per turn | in telemetry | one turn, for finding logs |

## Sequences

**A follow-up**

```mermaid
sequenceDiagram
    actor U as User
    participant C as Chat
    participant B as Context Builder
    participant M as Model
    U->>C: And what does the policy require?
    C->>B: rules, agents, request, earlier messages
    Note over B: request whole<br/>earlier questions whole<br/>answers whole or short<br/>evidence: listed fields only
    B-->>C: messages and a size report, or context_overflow
    C->>M: request
    M-->>C: delegate(payment-hold, task text)
```

**Delegation.** No history travels. The chat sends one task text; each specialist sends the next one a fixed sentence and named fields. Every agent builds its own context from that.

**A read through MCP**

```mermaid
sequenceDiagram
    participant A as Analyst
    participant G as MCP Gateway
    participant B as Context Builder
    participant M as Model
    M-->>A: get_payment(PAY-1042)
    Note over A: only the payment the user named
    A->>G: tools/call, for this user
    G-->>A: result (size, DLP and ownership checked)
    A->>B: call and result as one item
    Note over B: listed fields only
    B-->>A: messages
    A->>M: next step
```

**Restart (designed, not built)**

```mermaid
sequenceDiagram
    actor U as User
    participant C as Chat
    participant D as Chat database
    U->>C: signs in again
    C->>D: chats of this tenant and user, not expired
    D-->>C: requests, corrections, resource IDs, status, references
    C-->>U: the chat, with "ask again" where an answer was
    U->>C: ask again
    Note over C: a new task with a new check, not a saved answer
```

**Revocation.** Between two steps of a task, the next agent call and the next tool call are refused ([multi-hop](multi-hop.md)). In the chat there is nothing to withdraw from the model: a result of an authorized task was never among the items.

## Failures

| What | Result |
| --- | --- |
| No policy file, or an invalid one | the app does not start |
| Mandatory items do not fit | `context_overflow`; no model call |
| A tool result is larger than its limit | the same; nothing is cut |
| A field that is not listed | left out and counted, by number, never by value |
| An old message does not fit | short form, then left out, with a note to the model |
| Database missing (designed) | no saving and no reading back; a running chat goes on in memory |

## Long-term memory: rules, no code

If it is ever needed: only what the user asked to be remembered; each entry with its source, date, sensitivity and expiry; never a payment, a permission or an approval; readable and deletable by the user; and an entry is data to the model, never a rule.
