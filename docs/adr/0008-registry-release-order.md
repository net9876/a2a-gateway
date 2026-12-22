# ADR 0008: An older image never rolls the registry back

Date: 2026-12-19. Status: proposed (accepted when this pull request is merged). Requirements: REG-007. Amends ADR 0002, decision 1.

## Context

The gateway image carries the registry and applies it at start-up (ADR 0002). During the
rollout of the first real agent the new revision started and registered `payment-hold`. The
old revision still had the traffic and was scaled to zero; a request woke it 30 seconds
later. It applied its own, older registry, in which the agent does not exist, and so retired
it. `retired` is final, so the new revision failed on its next start and the gateway was down.
The rollout had reported success: its checks ran before that restart.

## Decision

1. **Registries are ordered.** The image carries `A2AGW_REGISTRY_RELEASE`, the commit time of
   the source it was built from. `registry_state.release` (migration 0005) keeps the highest
   one applied. Start-up and the admin API do not apply a registry with a lower release: they
   write nothing, log a warning and serve what the database holds. An image without a stamp
   counts as release 0.
2. **Retired by absence is not final.** An agent that was retired only because its manifest
   was missing may come back when a reviewed manifest names it again (audited as
   `agent.restore`). An agent retired by `state: retired` in its manifest stays retired.
3. **The rollout waits for the switch.** `deploy-lab` checks the gateway only after the new
   revision is ready and the old one is no longer active.

## Consequences

- To roll the registry back, revert the commit and deploy: a new release with the old content.
  Redeploying an old image keeps the newer registry.
- `a2agw manifest apply` is an explicit operator action and is not ordered.
- An active suspension still holds for a restored agent.
- MCP Gateway applies its registry the same way and has the same weakness.
