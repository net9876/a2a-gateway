# Context of the agents

What a model gets to see, who decides it, and what is kept. Decision: [ADR 0017](adr/0017-context-for-agents.md) (proposed).

Built: the library `agents/agent_context`, its use in the chat and the payment-hold agent, and the policy files in `agents/agent_context/policies/`. Designed only: everything marked so below, and the connection to a shared budget.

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
| Long-term notes | chat | 90 days, by policy | one user |
| Conversation | chat | with the session, or 24 hours after the last message with saved state | one chat |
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

**Restart**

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

## Summaries of long history

Off in the policy files here; `"compaction": {"enabled": true, ...}` turns it on. It costs one more model call in a turn where history no longer fits.

1. The builder reports that history was shortened or left out. Without that there is no summary.
2. The oldest turns, except the last `keep_recent`, go to the model under the policy `chat-summary`, as many as fit in one call. An older summary goes with them.
3. Code checks the text: not empty, within its size, and no word with a digit (ID, amount, date) that the source does not have. Otherwise it is not used, and the turn goes on without it.
4. The next requests have the summary instead of the old answers. The user's own messages stay beside it word for word; those with a word from `pin_words` (a limit or a correction) are chosen first, then those with an ID or a number.

The check does not find a sentence whose meaning was turned around. That is why the user's words stay beside the summary, and why a summary cannot start a task: only what was really said counts there. `pin_words` are English here; another language needs its own.

## Saved state

Off without `AGENT_STATE_URL`. The code is `agents/agent_state` (the store) and `agents/chat_orchestrator/saved.py` (what is written).

| Saved | Not saved |
| --- | --- |
| the user's messages as written | text and evidence from agents, unless `AGENT_STATE_ANSWERS=1` |
| questions and notes of the chat itself | a summary, unless answers are saved: it may repeat them |
| which messages are the goal, the limits and finished work | the content of an authorized task, in any setting |
| references: agent, task ID, trace ID, task type and resource | grants and tokens, in any setting |

- **Owner.** Every statement names the tenant and user of the sign-in. A chat ID alone finds nothing.
- **Version.** Each write names the version it read. A chat continued elsewhere is a conflict, found before an agent is called. Repeating a write changes nothing. A turn counts as finished only when it is saved.
- **Expiry.** `AGENT_STATE_HOURS`, 24 by default, after the last message. Expired rows are deleted when anybody signs in, so without sign-ins they stay longer. "Delete chat" on the page (`DELETE /api/chats/{id}`) removes one at once.
- **Set-up.** `python -m agent_state.migrate` creates the table. It has its own version table, so it can share a database, but a separate database with its own identity is better. `AGENT_STATE_ENTRA_AUTH=1` signs in with the app's identity.
- **Rollback.** Unset `AGENT_STATE_URL`: chats are in memory again, and rows stay until they are deleted.

The user's own messages are stored as typed. A card number or password in one is stored too, until it expires.

## Budget

`model_call` reserves the estimated input plus the longest answer, and settles with the provider's numbers. If those are unknown, or the call is cancelled, the whole reservation counts. `"budget": "required"` means no model call without a connected budget; `"measure"`, used here, lets calls pass. An implementation provides `Budget` in `agents/agent_context/budget.py`. The shared ledger does not exist yet, so nothing limits tokens today. The chat names its conversation as the task and the payment-hold agent the trace; both must become the root grant when the ledger is connected, or a retry would start a new budget.

## Measurements

Both agents call the model inside `model_call` (`agents/agent_context/calls.py`). It writes one span, `context.model_call`, in the trace of the turn, and these metrics. Labels are only names from the policy file and fixed words; no content, no IDs.

| Metric | Labels |
| --- | --- |
| `agent.context.section.size` (estimated tokens) | `policy`, `section` |
| `agent.context.utilization` | `policy` |
| `agent.context.build.duration`, `agent.model.call.duration` | `policy`; the second also `outcome` |
| `agent.context.items` | `policy`, `result` (`shortened`, `omitted`) |
| `agent.context.overflows` | `policy`, `section` |
| `agent.context.summaries` | `policy`, `result` (`used`, `rejected`, `failed`, `too_large`) |
| `agent.model.budget.refusals` | `policy` |
| `agent.model.token.usage` (from the provider) | `policy`, `type` (`input`, `output`) |

Export is on when `OTEL_EXPORTER_OTLP_ENDPOINT` is set. The dashboard is `observability/grafana/agent-context.json`; cost is tokens times a price typed into it. It has not been opened with live data yet, so the Prometheus names in it are the expected translation.

`uv run python scripts/compare_context.py` runs the agents' code from before ADR 0017 and today's on the same fixtures with a stand-in model. Estimated tokens, 2026-12-29:

| Fixture | Before | After | What changed |
| --- | --- | --- | --- |
| First question | 1333 | 1333 | nothing |
| Follow-up after an authorized review | 1383 | 1425 | the review's result no longer reaches the model |
| Evidence with an extra field | 1419 | 1398 | the extra field no longer does |
| 41 messages, correction in the first | 5711 | 7118 | the correction is kept; before, it was lost |
| Long request with a limit at its end | 2071 | 3042 | the limit is kept; before, it was cut off |
| Payment-hold agent, both tools | 2876 | 2831 | the extra field no longer reaches the model |

So the gain is in correctness and access, not in cost: long chats need more input than before. The estimate is about twice the real number for English. Whether a real model answers better was not measured; that needs paid calls.

## Failures

| What | Result |
| --- | --- |
| No policy file, or an invalid one | the app does not start |
| Mandatory items do not fit | `context_overflow`; no model call |
| A tool result is larger than its limit | the same; nothing is cut |
| A field that is not listed | left out and counted, by number, never by value |
| An old message does not fit | short form, then left out, with a note to the model |
| A summary fails or is not acceptable | the turn goes on without it |
| The budget refuses or cannot be asked | `budget_exceeded`; no model call |
| Database missing | no saving and no reading back; a running chat goes on in memory. Deleting fails with an error |
| A chat was continued in another window | the later turn does not start; the page shows the latest state |
| The app stopped during a turn | the chat says so; repeating is the user's choice, because the agent may have run |

## Long-term notes

Off without `AGENT_STATE_NOTES=1` (and `AGENT_STATE_URL`). The user writes a note in its own form on the chat page. Nothing else writes one: no model, no agent and no chat message.

- Each note has its source, date, sensitivity and expiry. The user sees and deletes notes on the same page.
- `private` notes are shown to the user only. Which kinds reach the model is `to_model` in `agents/chat_orchestrator/notes-policy.json`, next to the days, the number and length of notes and the refused words.
- Refused: anything with a number or an ID, and words for payments, approvals, permissions and passwords. The word list is English and only helps the user. The protection is elsewhere: a note is data in the user's role, its numbers are not facts for a task, and the gateway checks a grant against the user's own message.
- Notes are read again for every turn, so a deleted note is not used in the next one. What the assistant already said with its help stays in that chat.
- A normal note can reach an agent, when the model puts it into a task.
- Old notes are left out first when section `memory` is full. Without the database a turn runs without notes.

## Access to references

A saved chat or an answer has task IDs, trace IDs and names of payments. Reading what is behind one is always a new, checked request:

| Reference | Who checks, each time | Test |
| --- | --- | --- |
| Saved chat, note | the store, by tenant and user of the sign-in | `test_an_id_alone_finds_nothing`, `test_notes_belong_to_one_user_and_expire` |
| A2A task (`GetTask`, subscribe, cancel) | A2A Gateway: owner; under a grant also that this grant opened it and still holds | `test_follow_up_needs_the_grant_that_opened_the_task`, `test_user_ends_the_task_for_every_agent_and_tool` |
| List of tasks | A2A Gateway: pages come from its own ownership store, so a page token cannot reach other users' tasks; refused under a grant | `test_lists_only_own_tasks_for_the_alias`, `test_paging_and_filters` |
| List of agents | A2A Gateway: under a grant only the next agent | `test_discovery_shows_only_the_next_agent` |
| List of tools and a call | MCP Gateway: only the tools of the grant, asked again at every call | its `test_authority_decides_calls_and_listing` |
| Fields of a result | MCP Gateway: `result_fields` of the server manifest | its `test_result_fields.py` |
| Payment by name | the payment server, with the user's own token | "Bob asks the same" in `scripts/e2e_multi_hop.py` |

There is no reference that opens content by itself, and no component caches the result of a review for a later turn.

## Check it locally

```bash
uv run pytest tests/test_agent_context.py tests/test_context_metrics.py tests/test_context_compaction.py tests/test_chat_state.py tests/test_chat_notes.py
A2AGW_TEST_DATABASE_URL=postgresql+asyncpg://… uv run pytest tests/test_chat_database.py   # PostgreSQL only
uv run python scripts/e2e_multi_hop.py --mcp-gateway ../mcp-gateway   # about two minutes
uv run python scripts/compare_context.py
```

The second command runs both gateways, the agents and the MCP servers as real processes. Its lines "Context: …" cover two users at once, a follow-up, a restart, a small window, a lost database and a demanded budget. Entra and the chat's model are stand-ins: it proves the boundaries, not the quality of a model's answer or summary.

## Rollout

Each step needs the owner's approval. Every switch is off by default, so step 1 only brings the Context Builder, the measurements and the field lists.

1. **Images.** MCP Gateway first, then its manifests: an older image refuses `result_fields`. Then this repository's `deploy-lab`. No migration of the gateway's database.
2. **Telemetry.** `otlp_endpoint` and `otlp_headers_secret` in `terraform.tfvars`, then apply. MCP Gateway's Grafana token is read from its vault, so there is one token to rotate. The gateway, the chat and the two payment-hold agents may read that one secret; the multi-hop agents record nothing and get neither the secret nor the endpoint. Look at the measurements for some days (`observability/grafana/agent-context.json`): sizes, items left out, `context_overflow`. Change the policy file by pull request, with a new version.
3. **Saved chats.** Decide first how long users' own words may be kept (`chat_state_hours`, 24 by default; backups of the server keep deleted rows for its backup period). Then `chat_state_enabled = true` and apply, set the GitHub variable `LAB_CHAT_STATE=true`, and run `deploy-lab`. Between the two the chat goes on in memory only.

   | Who | May do in `a2agw_chat` |
   | --- | --- |
   | Job `caj-a2agw-chat-db`, with the gateway's identity (administrator of the server already) | Make the chat's role and the tables: `python -m agent_state.prepare` |
   | The chat's identity | Read, add, change and delete rows. No change of tables, no right on tables of other databases |

   The workflow runs the job with the new image before it rolls out the chat, and stops when the job fails.
4. **Notes.** `chat_notes_enabled = true`, after step 3.
5. **Summaries.** `compaction.enabled` in `chat.json`. Costs one more model call when a chat gets long. Read some summaries of synthetic chats first.
6. **Budget.** `"budget": "required"` only when a budget service is connected: without one no model call is made.

## Smoke test in Azure

With A (PAY-1042 is shared with them) and B (it is not). Uses the paid model. Steps 4 to 7 need saved chats and notes.

| # | Do | Expect |
| --- | --- | --- |
| 1 | A asks "Have fraud and compliance review the hold on PAY-1042." | Reason, risk signals, policy |
| 2 | A asks in the same chat "Review the hold on PAY-1042 again." | A new review: three more agent calls in the audit |
| 3 | B asks the same as A | No record; no call to `fraud-check` |
| 4 | Restart the chat's revision, A signs in again | The chat is there; the reviews say that the answer was not saved |
| 5 | A goes on in that chat | A new review |
| 6 | A keeps the note "Answer in short sentences.", tries "Release PAY-1042", deletes the first | Kept, refused, gone |
| 7 | B signs in | Neither A's chats nor A's notes |
| 8 | Search the logs and traces of 1 to 7 | Sizes and counts; no question, answer, note, payment or token |

**Azure result, 2026-12-30 (rollout step 1 only):**

| # | Result |
| --- | --- |
| 1 | Passed. Reason, risk signals and policy; 5 min 22 s, because the apps started from zero |
| 2 | Passed. All three agents and all three tools ran again (audit); 6 s. The text is the same because the data is, and these agents write it without a model |
| 3 | Passed. The payment server refused the read; no call to `fraud-check` or `compliance-check` |
| 4 to 7 | Not run: saved chats and notes are off in the lab |
| 8 | Partly. 1,153 log lines of the apps: no question, payment detail, policy text or token. The audit names the payment ID as the resource of the grant, by design. Traces and measurements were not checked: the lab's A2A apps have no `OTEL_EXPORTER_OTLP_ENDPOINT`, so they export none |

"Release PAY-1042." in A's chat was refused by the planner; no agent was called.

**Azure result, 2026-12-30, after rollout steps 2 and 3:**

| What | Result |
| --- | --- |
| Database | Passed. The job made the role and both tables (`database ready, role created`), and the workflow rolled out the chat after it |
| 1 | Passed. Three agents and three tools ran under one trace ID; 5 min 15 s from zero. No "could not be saved" in the log |
| Trace in Grafana | Looked at and accepted by the owner. The spans were not checked for content |
| 4, 5, 7 (chats) | The owner reported the chat test as done. The logs up to 16:05 UTC show one question and no start of the chat after it stopped, so they do not confirm that a chat comes back after a stop |
| 6, 7 (notes) | Not run: notes are off |
| 8 | Logs passed: 586 lines without question, payment detail, e-mail address or token |

## Operations

| What you see | Do |
| --- | --- |
| `context_overflow` | One mandatory item is too large. The size per section in the measurements shows which; raise that section, or shorten the agent list |
| Many items left out | Raise `history`, or switch summaries on |
| `budget_exceeded` for everybody | The budget service does not answer, or none is connected and the policy demands one |
| "could not be saved" in the log | The database does not answer. Chats go on in memory and are saved again with the next turn |
| A user wants their data deleted | They delete chats and notes on the page; or delete the rows of their object ID in `agent_conversations` and `agent_notes` |

## Rollback

Each switch goes back by itself. For saved chats: `LAB_CHAT_STATE=false`, then `chat_state_enabled = false`; that apply deletes the database with all chats. Otherwise unset the variable or change the policy file, and deploy. Chats are then in memory again; saved rows stay until they are deleted. `result_fields`: take the lists out of the manifests before an older MCP Gateway image runs. The chat's tables do not touch the gateway's, so an older chat image can run beside them.
