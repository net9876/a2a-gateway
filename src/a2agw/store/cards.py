"""Verified Agent Cards in the database (REG-009, ADR 0014).

A check has three steps, so that no lock or transaction is open while an agent is called:

1. ``claim``: a short transaction leases agents that are due and raises their ``attempt``.
2. The caller fetches and judges the card (``registry/verify.py``).
3. ``record``: a short transaction writes the result, but only if the approved manifest is
   still the one the check was made for (``binding``) and no newer check was started
   (``attempt``). Anything else is a stale result and changes nothing.

Only a card that matches the approved manifest is ever published. A changed card is kept as a
``candidate`` for review; approving it is a pull request that changes the pin.
"""

from __future__ import annotations

import logging
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any, Literal

from a2a.client.card_resolver import parse_agent_card
from sqlalchemy import and_, exists, or_, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import defer

from a2agw.registry.cards import CardError, card_pin
from a2agw.registry.manifests import AgentManifest, CardEntry, parse_agent
from a2agw.registry.verify import CardCheck, card_binding, card_changes, card_entry
from a2agw.store import models as m
from a2agw.store.changes import audit_change, bump, lock_registry

log = logging.getLogger(__name__)

ACTOR = "system:card-check"

_LIGHT = defer(m.AgentCardState.candidate)
"""Polling does not read candidates: they are for review only."""

Change = Literal["verified", "restored", "blocked"]


@dataclass(frozen=True, slots=True)
class Schedule:
    revalidate_seconds: float = 3600.0
    """Between two checks of a verified card; 0: only pending, blocked and failed ones."""
    retry_min_seconds: float = 30.0
    retry_max_seconds: float = 900.0

    def retry(self, failures: int) -> float:
        """Exponential: 30 s, 1 min, 2 min, ... up to the maximum."""
        return min(self.retry_max_seconds, self.retry_min_seconds * 2 ** min(failures - 1, 20))


@dataclass(frozen=True, slots=True)
class Claim:
    manifest: AgentManifest
    attempt: int


def transition(
    status: str,
    known: tuple[str | None, str | None],
    check: CardCheck,
) -> Change | None:
    """What a check changes. ``known``: reason and pin of the drift already recorded."""
    if check.outcome == "verified":
        return {"pending": "verified", "blocked": "restored"}.get(status)  # type: ignore[return-value]
    if check.outcome == "rejected" and (status != "blocked" or known != (check.reason, check.pin)):
        return "blocked"
    return None


async def ensure(session: AsyncSession, now: datetime) -> None:
    """Give every approved agent a state for its current manifest: new agents, agents from
    before migration 0006, and agents whose pin, keys or address changed start as ``pending``
    and are due at once. Other manifest changes (allowed callers, for example) keep the
    verified card. Writes nothing when all is up to date."""
    states = {s.alias: s for s in await session.scalars(select(m.AgentCardState).options(_LIGHT))}
    agents = await session.scalars(
        select(m.RegistryAgent).where(m.RegistryAgent.state == "approved")
    )
    for agent in agents.all():
        state = states.get(agent.alias)
        if state is not None and state.manifest_hash == agent.manifest_hash:
            continue
        binding = card_binding(parse_agent(agent.alias, agent.manifest))
        if state is None:
            state = m.AgentCardState(alias=agent.alias, attempt=0)
            session.add(state)
        if state.binding != binding:
            state.binding = binding
            state.status = "pending"
            state.reason = state.candidate = state.candidate_sha256 = None
            state.snapshot_id = state.last_error = state.lease_until = None
            state.checked_at = state.verified_at = None
            state.failures = 0
            state.attempt += 1  # a check that is still running was made for the old manifest
            state.changed_at = state.retry_at = now
        state.manifest_hash = agent.manifest_hash
        state.manifest_revision = agent.revision
    await session.flush()


async def make_due(session: AsyncSession, now: datetime, *, verified: bool = False) -> None:
    """Check now instead of waiting for the retry time; ``verified`` ones too on request."""
    query = select(m.AgentCardState).options(_LIGHT)
    if not verified:
        query = query.where(m.AgentCardState.status != "verified")
    for state in await session.scalars(query):
        state.retry_at = now


async def claim(
    session: AsyncSession,
    now: datetime,
    schedule: Schedule,
    *,
    limit: int,
    lease_seconds: float,
    due_by: datetime | None = None,
) -> list[Claim]:
    """Lease up to ``limit`` agents that are due (``due_by``: were due then). Other replicas skip
    them until the result is recorded or the lease ends. Suspended agents are left alone (kill switch)."""
    state = m.AgentCardState
    due_by = due_by or now
    due = state.retry_at <= due_by
    if schedule.revalidate_seconds > 0:
        before = due_by - timedelta(seconds=schedule.revalidate_seconds)
        due = or_(
            due,
            and_(state.retry_at.is_(None), state.status == "verified", state.verified_at <= before),
        )
    suspended = exists().where(
        m.Suspension.kind == "agent",
        m.Suspension.target == state.alias,
        m.Suspension.lifted_at.is_(None),
    )
    rows = await session.execute(
        select(state, m.RegistryAgent.manifest)
        .join(m.RegistryAgent, m.RegistryAgent.alias == state.alias)
        .where(
            due,
            or_(state.lease_until.is_(None), state.lease_until <= now),
            m.RegistryAgent.state == "approved",
            m.RegistryAgent.manifest_hash == state.manifest_hash,
            ~suspended,
        )
        .options(_LIGHT)
        .order_by(state.retry_at, state.verified_at, state.alias)
        .limit(limit)
        .with_for_update(of=state, skip_locked=True)
    )
    claims: list[Claim] = []
    for row, manifest in rows.all():
        row.attempt += 1
        row.lease_until = now + timedelta(seconds=lease_seconds)
        claims.append(Claim(parse_agent(row.alias, manifest), row.attempt))
    return claims


async def record(
    session: AsyncSession,
    manifest: AgentManifest,
    check: CardCheck,
    now: datetime,
    schedule: Schedule,
    *,
    attempt: int | None,
    actor: str = ACTOR,
) -> Change | None:
    """Write the result of a check. ``attempt`` is the claim's; None is a changed card seen by
    a call, which may only block. Returns what changed for callers, if anything."""
    await lock_registry(session)
    state = await session.get(
        m.AgentCardState, manifest.alias, with_for_update=True, populate_existing=True
    )
    agent = await session.get(m.RegistryAgent, manifest.alias, populate_existing=True)
    if state is None or agent is None or agent.state != "approved":
        return None
    binding = card_binding(manifest)
    current = card_binding(parse_agent(agent.alias, agent.manifest))
    if not binding == state.binding == current:
        return None  # another manifest was approved meanwhile
    if attempt is None:
        if check.outcome != "rejected":
            return None
        state.attempt += 1  # a check that started before this one must not undo it
    elif attempt != state.attempt:
        return None

    state.lease_until = None
    state.checked_at = now
    change = transition(state.status, (state.reason, state.candidate_sha256), check)
    before = _view(state)
    if check.outcome == "unavailable":
        state.failures += 1
        state.last_error = check.detail or check.reason
        state.retry_at = now + timedelta(seconds=schedule.retry(state.failures))
        return None

    state.last_error = None
    if check.outcome == "verified":
        if state.snapshot_id is None:
            snapshot = m.AgentCardSnapshot(
                alias=agent.alias,
                binding=binding,
                card_sha256=check.pin,
                card=check.card_json,
                signature_kid=check.kid,
                manifest_hash=agent.manifest_hash,
                manifest_revision=agent.revision,
                verified_at=now,
            )
            session.add(snapshot)
            await session.flush()
            state.snapshot_id = snapshot.id
        state.status = "verified"
        state.reason = state.candidate = state.candidate_sha256 = state.retry_at = None
        state.verified_at = now
        state.failures = 0
    else:
        state.failures = 1 if change else state.failures + 1
        state.retry_at = now + timedelta(seconds=schedule.retry(state.failures))
        if change:
            state.status, state.reason = "blocked", check.reason
            state.candidate, state.candidate_sha256 = check.card_json, check.pin
    if change is None:
        return None
    state.changed_at = now
    after = _view(state)
    if change == "blocked" and check.card_json is not None:
        approved = await session.scalar(
            select(m.AgentCardSnapshot.card)
            .where(m.AgentCardSnapshot.alias == agent.alias)
            .order_by(m.AgentCardSnapshot.id.desc())
            .limit(1)
        )
        after["changes"] = card_changes(approved, check.card_json)
    audit_change(session, actor, f"card.{change}", agent.alias, before, after)
    await bump(session)
    return change


def _view(state: m.AgentCardState) -> dict[str, Any]:
    return {
        "status": state.status,
        "reason": state.reason,
        "binding": state.binding,
        "manifest_hash": state.manifest_hash,
        "manifest_revision": state.manifest_revision,
        "snapshot_id": state.snapshot_id,
        "candidate_sha256": state.candidate_sha256,
    }


async def entries(
    session: AsyncSession, agents: Mapping[str, AgentManifest]
) -> dict[str, CardEntry]:
    """Cards for the registry being loaded, in one query. An entry counts only for the
    manifest it was checked for, whoever wrote either of them."""
    rows = await session.execute(
        select(
            m.AgentCardState.alias,
            m.AgentCardState.binding,
            m.AgentCardState.status,
            m.AgentCardState.reason,
            m.AgentCardSnapshot.card,
        ).outerjoin(m.AgentCardSnapshot, m.AgentCardSnapshot.id == m.AgentCardState.snapshot_id)
    )
    out: dict[str, CardEntry] = {}
    for alias, binding, status, reason, card in rows.all():
        manifest = agents.get(alias)
        if manifest is None or binding != card_binding(manifest):
            continue
        if status == "blocked":
            out[alias] = CardEntry("blocked", reason)
        elif status == "verified" and card is not None:
            try:
                if card_pin(card) == manifest.card_sha256:
                    out[alias] = card_entry(manifest, parse_agent_card(dict(card)))
                    continue
            except CardError:
                pass
            log.error("stored card of %s does not match its pin; not listed", alias)
    return out


# --- Views for operators ------------------------------------------------------------------


def _time(value: datetime | None) -> str | None:
    return value.isoformat() if value else None


def state_view(state: m.AgentCardState) -> dict[str, Any]:
    return {
        "status": state.status,
        "reason": state.reason,
        "changed_at": _time(state.changed_at),
        "verified_at": _time(state.verified_at),
        "checked_at": _time(state.checked_at),
        "failures": state.failures,
        "last_error": state.last_error,
        "retry_at": _time(state.retry_at),
        "candidate_sha256": state.candidate_sha256,
    }


async def states(session: AsyncSession) -> dict[str, dict[str, Any]]:
    rows = await session.scalars(
        select(m.AgentCardState).options(_LIGHT).order_by(m.AgentCardState.alias)
    )
    return {s.alias: state_view(s) for s in rows}


async def detail(session: AsyncSession, alias: str) -> dict[str, Any] | None:
    """For review: the last verified card, what the agent serves instead, and the history."""
    state = await session.get(m.AgentCardState, alias)
    if state is None:
        return None
    history = list(
        await session.scalars(
            select(m.AgentCardSnapshot)
            .where(m.AgentCardSnapshot.alias == alias)
            .order_by(m.AgentCardSnapshot.id.desc())
            .limit(20)
        )
    )
    approved = history[0].card if history else None
    return {
        "alias": alias,
        **state_view(state),
        "manifest_hash": state.manifest_hash,
        "manifest_revision": state.manifest_revision,
        "last_verified_card": approved,
        "candidate": state.candidate,
        "changes": card_changes(approved, state.candidate) if state.candidate else None,
        "history": [
            {
                "id": s.id,
                "card_sha256": s.card_sha256,
                "signature_kid": s.signature_kid,
                "manifest_hash": s.manifest_hash,
                "manifest_revision": s.manifest_revision,
                "verified_at": _time(s.verified_at),
            }
            for s in history
        ],
    }
