# ADR 0011: Card signatures add to the pin, they do not replace it

Date: 2026-12-22. Status: proposed (accepted when this pull request is merged). Requirements: REG-008, REG-006. Builds on architecture D4.

## Context

A pin says "this is the card the registry approved". It does not say who made the card. When an agent changes, the person who approves the new pin sees only a new hash and has to trust that the card came from the agent's owner and not from whoever controls its host. A2A 1.0 lets the owner sign the card (JWS over the canonical card, section 8.4).

## Decision

1. **Keys in the manifest.** `card_keys` lists up to five public keys (JWK: EC, Ed25519 or RSA of at least 2048 bits), approved by pull request like everything in `registry/`. The schema has no field for private or symmetric keys.

   ```yaml
   card_keys:
     - {kty: EC, crv: P-256, kid: owner-2026, alg: ES256, x: "...", y: "..."}
   ```

2. **Pin and signature.** With `card_keys`, a card is used only if the pin matches *and* at least one pinned key signed it. Without `card_keys` nothing changes; no agent has to sign.
3. **On every fetch.** The pin leaves `signatures` out, so a removed signature does not change it. The signature is therefore checked each time the card is read. A failure makes the agent unavailable and writes `registry.signature_rejected`.
4. **`a2agw pin` checks first.** It prints no pin for a card that fails, so nobody approves one by accident.
5. **The card does not choose its key.** `jku` is ignored and nothing is fetched. Each key is used only with its own algorithm.
6. The SDK's canonicalization and verifier are used, so cards signed with an A2A SDK verify.

## Alternatives

**Accept any card with a valid signature, without a pin.** Less work when an agent changes, but then an owner's key could widen what an agent offers without review. Approval stays a merged pull request.

## Consequences

- Key rotation: add the new key, let the owner sign with both or switch, then remove the old key.
- The gateway's own card stays unsigned. It rewrites the agent's card, so the agent's signature no longer applies.
- No agent in the lab signs its card today, so this is covered by tests only.
