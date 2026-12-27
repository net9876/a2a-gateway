# ADR 0014: The registry keeps verified cards and checks them without waiting for a call

Date: 2026-12-27. Status: proposed (accepted when this pull request is merged). Requirements: REG-009, REG-005, REG-003, REG-008. Builds on ADR 0002 (approval in Git) and ADR 0011 (signatures).

## Context

The gateway read an agent's card only when someone called the agent. Two things followed. `GET /agents` could show only a name, so a caller that chooses an agent by its skills had to fetch every card, which wakes every agent. And a card that changed on an agent nobody called stayed unnoticed until the next call.

## Decision

1. **The database keeps the verified card.** A card that passes the pin and signature checks is stored as JSONB in `agent_card_snapshot`, with the alias, pin, signing key, manifest hash and revision, and time. Rows are never changed or deleted, so they are the history. `agent_card_state` holds one row per agent: the current status and the schedule.
2. **A result counts only for the manifest it was made for.** Every state carries a *binding*: a hash of the alias, addresses, pin and keys. If any of these change, the agent goes back to `pending` and its new card must be verified. Other manifest edits, such as allowed callers, keep the verified card. A result for an older manifest, or from a check that a newer one overtook, is dropped.
3. **Approval stays in Git.** A changed card is kept as a candidate for review and never published. Only a merged pull request with a new pin approves it.
4. **`GET /agents` answers from memory.** It adds the description and skills from the stored card and lists only agents whose status is `verified`. No agent and no card query is involved. Addresses of the agent that appear in these texts are replaced.
5. **Checks run in the background** on every replica. A short transaction leases the agents that are due, the fetch runs without any lock or transaction, and a second short transaction records the result. Pin and signature are both checked every time.
6. **A changed card and an unreachable agent are different.** A wrong pin, a missing or invalid signature or an unreadable card blocks the agent: calls and its card endpoint answer 503, and the listing leaves it out. A timeout, connection error or HTTP error changes nothing for callers; the check is repeated, with waits that double from 30 seconds to 15 minutes.
7. **A block reaches every replica** through the registry generation, like the kill switch. A call that meets a changed card blocks the agent in the same way.
8. **A block ends** when the agent serves the approved card again, or when a new pin is approved and the new card passes.
9. **Calls still verify the card themselves.** The background check adds to that and replaces nothing. A `pending` agent can therefore be called but is not listed.

Without a database the same rules run in the memory of the one process.

## Alternatives

- **Fetch the cards when someone lists.** Slow, and it wakes agents that scale to zero.
- **Copy description and skills into the manifest.** The copy can say something else than the card the owner approved.
- **Lift a block only by hand.** Safer after an attack, but every short mistake at an agent would then need an operator. The kill switch covers the case where someone wants the agent off.

## Consequences

- A changed card on an idle agent is found within the interval (`A2AGW_CARD_REVALIDATE_SECONDS`, one hour by default) plus up to 10 seconds, while at least one gateway replica runs.
- A gateway that scales to zero checks nothing while it is down. It checks what is overdue when it starts. Checks at fixed times need a replica that stays up or a scheduled `a2agw cards check`, and both cost money.
- Every check wakes an agent that scales to zero.
- An agent that is unreachable stays listed with its last verified card. `verified_at` shows how old that is.
- Migration 0006 must be undone before an older image that migrates at start runs on the same database. See [operations](../agent-cards.md).
