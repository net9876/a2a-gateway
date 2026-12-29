# Verified Agent Cards: listing, checks and operations

How the gateway keeps each agent's approved card, what `GET /agents` returns, and what to do when a card changes. Decision: [ADR 0014](adr/0014-verified-agent-cards.md). Requirements: REG-005, REG-009.

## `GET /agents`

Needs a bearer token. Returns the agents this caller may discover, sorted by alias:

```json
{
  "agents": [
    {
      "alias": "echo",
      "name": "Echo",
      "card_url": "https://gateway.example/agents/echo/.well-known/agent-card.json",
      "description": "Repeats what it is told.",
      "skills": [
        {
          "id": "echo",
          "name": "Echo",
          "description": "Returns the text of the message.",
          "tags": ["test"]
        }
      ]
    }
  ]
}
```

An agent is listed only if it is approved, not suspended, allowed for the caller, and its stored card was verified for the current manifest. The answer comes from memory and wakes no agent. Being listed does not grant a call: `agent.call` is decided separately. Descriptions and skills are text from the agent's owner, so a model that reads them should treat them as data.

## States

| Status | Meaning | Listed | Calls |
| --- | --- | --- | --- |
| `pending` | New agent, or its pin, keys or address changed; not verified yet | no | allowed if the card passes the check made for the call |
| `verified` | The approved card was seen and passed | yes | allowed |
| `blocked` | The agent serves another card than the approved one | no | 503 |

Reasons for `blocked`: `pin_mismatch`, `signature_missing`, `signature_invalid`, `card_invalid`.

An agent that does not answer keeps its status. `last_error` says why (`timeout`, `connect`, `http_503`, `not_json`, `credential_missing`) and `retry_at` when it is tried again.

## Settings

| Variable | Default | Meaning |
| --- | --- | --- |
| `A2AGW_CARD_CHECK_ENABLED` | `true` | Background checks in this process |
| `A2AGW_CARD_REVALIDATE_SECONDS` | `3600` | Time between checks of a verified card; `0` checks only new, blocked and unreachable agents |
| `A2AGW_CARD_CHECK_TIMEOUT_SECONDS` | `30` | Limit for one check |
| `A2AGW_CARD_CHECK_CONCURRENCY` | `4` | Checks at the same time per replica |
| `A2AGW_CARD_CHECK_POLL_SECONDS` | `10` | How often a replica looks for agents that are due |
| `A2AGW_CARD_RETRY_MIN_SECONDS`, `A2AGW_CARD_RETRY_MAX_SECONDS` | `30`, `900` | Wait after a failed check; doubles between the two |

**How fresh.** While a replica runs, a changed card is found within the interval plus the poll time. The other replicas follow at their next registry refresh (`A2AGW_REGISTRY_REFRESH_SECONDS`). A gateway that scales to zero checks nothing while it is down and catches up when it starts.

**Cost.** Each check wakes an agent that scales to zero. Its cold start must fit into `A2AGW_CARD_CHECK_TIMEOUT_SECONDS` (30 by default, 120 in the lab); otherwise a new agent is never verified, because it is asleep again at the next try. Checks do not keep the gateway itself awake. For checks at fixed times without traffic, keep one replica running or run `a2agw cards check --all` on a schedule.

## Commands

```bash
uv run a2agw cards status          # status of every agent
uv run a2agw cards check           # check what is new, blocked or due; exit code 1 if any is not verified
uv run a2agw cards check --all     # check every agent
uv run a2agw cards show <alias>    # approved card, changed card, differences, history
```

The admin API has the same: `GET /admin/v1/agents` (field `card`) and `GET /admin/v1/agents/{alias}/card`. Both, and `cards show`, return cards as the agent serves them, internal addresses included, so they are for operators only.

Audit events: `registry.card_verified`, `registry.card_restored`, `registry.pin_mismatch`, `registry.signature_rejected`, `registry.card_rejected`. `a2agw changes` lists the changes with their state before and after.

## When an agent is blocked

1. Run `a2agw cards show <alias>` and read `reason` and `changes`.
2. If the change is not wanted, have the agent's owner put the approved card back. The next check lifts the block; `a2agw cards check` does it at once.
3. If the change is wanted, print the new pin with `a2agw pin <alias>`, approve it by pull request to `registry/`, then run `a2agw manifest apply`. The gateway checks the new card right after that.

## Migration and backfill

Migration `0006` adds two tables and the column `registry_agent.revision`. It runs with `a2agw db upgrade` or at start, like the others, and calls no agent.

Agents that are already approved start as `pending`. The first background round, or `a2agw cards check`, fetches and verifies their cards. Until then they can be called but are not listed. Repeating the migration, `manifest apply` or the check changes nothing further.

## Rollback

- **Only the background checks:** set `A2AGW_CARD_CHECK_ENABLED=false`. Stored cards stay in use and calls still verify the card. An agent that is blocked stays blocked until `a2agw cards check` finds the approved card.
- **The whole change:** with `A2AGW_DATABASE_MIGRATE_ON_START=true` an older image does not start on a database at `0006`, because it does not know that migration. Stop the gateway, run `a2agw db downgrade 0005` with the *new* image, then start the old one. This deletes the stored cards and their history; the audit log keeps the changes. The cards are fetched again after the next upgrade.
