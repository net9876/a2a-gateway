"""Background checks of Agent Cards, with or without traffic (REG-009, ADR 0014).

Every replica runs a ``CardChecker``. Each round it leases the agents that are due, fetches
their cards at the same time up to ``concurrency``, and records the results. With a database
the lease and the result are shared, so an agent is checked by one replica; without one
(local demo) ``MemoryCards`` keeps the same state in the process.
"""

from __future__ import annotations

import logging
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import Protocol

import anyio
import httpx
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from a2agw.audit.events import AuditEvent, AuditSink
from a2agw.registry.manifests import AgentManifest, CardEntry, ManifestError, Registry
from a2agw.registry.verify import CardCheck, card_entry, check_card
from a2agw.store import cards as store
from a2agw.store.cards import Change, Claim, Schedule
from a2agw.store.changes import lock_registry
from a2agw.store.db import transaction
from a2agw.store.models import utcnow

log = logging.getLogger(__name__)

OpenClient = Callable[[AgentManifest], httpx.AsyncClient]
"""A client that carries only the agent's own credential; raises ``ManifestError`` when that
credential is not configured on this replica."""


def rejection_event(alias: str, reason: str) -> AuditEvent:
    if reason.startswith("signature_"):
        return AuditEvent("registry.signature_rejected", "deny", reason, alias=alias)
    if reason == "pin_mismatch":
        return AuditEvent("registry.pin_mismatch", "deny", "card_changed", alias=alias)
    return AuditEvent("registry.card_rejected", "deny", reason, alias=alias)


class CardStore(Protocol):
    def now(self) -> datetime: ...

    async def claim(self, *, due_by: datetime, limit: int, lease_seconds: float) -> list[Claim]: ...

    async def record(
        self, manifest: AgentManifest, check: CardCheck, *, attempt: int | None
    ) -> Change | None: ...

    async def make_due(self, *, verified: bool = False) -> None: ...


class SqlCards:
    def __init__(
        self,
        sessions: async_sessionmaker[AsyncSession],
        schedule: Schedule,
        *,
        clock: Callable[[], datetime] = utcnow,
    ) -> None:
        self._sessions, self._schedule, self._clock = sessions, schedule, clock

    def now(self) -> datetime:
        return self._clock()

    async def claim(self, *, due_by: datetime, limit: int, lease_seconds: float) -> list[Claim]:
        now = self._clock()
        async with transaction(self._sessions) as s:
            await lock_registry(s)
            await store.ensure(s, now)
            return await store.claim(
                s, now, self._schedule, limit=limit, lease_seconds=lease_seconds, due_by=due_by
            )

    async def record(
        self, manifest: AgentManifest, check: CardCheck, *, attempt: int | None
    ) -> Change | None:
        async with transaction(self._sessions) as s:
            return await store.record(
                s, manifest, check, self._clock(), self._schedule, attempt=attempt
            )

    async def make_due(self, *, verified: bool = False) -> None:
        async with transaction(self._sessions) as s:
            await lock_registry(s)
            await store.ensure(s, self._clock())
            await store.make_due(s, self._clock(), verified=verified)


@dataclass(slots=True)
class _State:
    status: str = "pending"
    due: datetime | None = None
    failures: int = 0
    attempt: int = 0
    known: tuple[str | None, str | None] = (None, None)


@dataclass(slots=True)
class MemoryCards:
    """The same rules for a registry read from files: one process, one fixed registry."""

    registry: Registry
    schedule: Schedule
    clock: Callable[[], datetime] = utcnow
    cards: dict[str, CardEntry] = field(default_factory=dict[str, CardEntry])
    _states: dict[str, _State] = field(default_factory=dict[str, _State])

    def now(self) -> datetime:
        return self.clock()

    async def claim(self, *, due_by: datetime, limit: int, lease_seconds: float) -> list[Claim]:
        now = self.clock()
        out: list[Claim] = []
        for alias, manifest in self.registry.agents.items():
            if manifest.state != "approved":
                continue
            state = self._states.setdefault(alias, _State(due=due_by))
            if state.due is not None and state.due <= due_by and len(out) < limit:
                state.attempt += 1
                state.due = now + timedelta(seconds=lease_seconds)
                out.append(Claim(manifest, state.attempt))
        return out

    async def record(
        self, manifest: AgentManifest, check: CardCheck, *, attempt: int | None
    ) -> Change | None:
        alias, now = manifest.alias, self.clock()
        state = self._states.setdefault(alias, _State(due=now))
        if attempt is None:
            if check.outcome != "rejected":
                return None
            state.attempt += 1
        elif attempt != state.attempt:
            return None
        change = store.transition(state.status, state.known, check)
        if check.outcome == "verified":
            assert check.card is not None
            state.status, state.failures, state.known = "verified", 0, (None, None)
            wait = self.schedule.revalidate_seconds
            state.due = now + timedelta(seconds=wait) if wait > 0 else None
            self.cards[alias] = card_entry(manifest, check.card)
            return change
        state.failures = 1 if change else state.failures + 1
        state.due = now + timedelta(seconds=self.schedule.retry(state.failures))
        if check.outcome == "rejected":
            state.status, state.known = "blocked", (check.reason, check.pin)
            self.cards[alias] = CardEntry("blocked", check.reason)
        return change

    async def make_due(self, *, verified: bool = False) -> None:
        for state in self._states.values():
            if verified or state.status != "verified":
                state.due = self.clock()


class CardChecker:
    def __init__(
        self,
        cards: CardStore,
        open_client: OpenClient,
        audit: AuditSink,
        on_change: Callable[[], Awaitable[object]],
        *,
        timeout: float = 30.0,
        concurrency: int = 4,
    ) -> None:
        """``on_change`` puts a changed state into force on this replica at once. The others
        see the new generation on their next poll."""
        self._cards = cards
        self._open = open_client
        self._audit = audit
        self._on_change = on_change
        self._timeout = timeout
        self._concurrency = concurrency
        self._wake = anyio.Event()

    async def run_once(self) -> dict[str, CardCheck]:
        """Check everything that is due now. Returns the checks by alias."""
        done: dict[str, CardCheck] = {}
        started = self._cards.now()  # an agent that fails is not taken up again in this round
        while True:
            claims: list[Claim] = []
            # Shielded like every registry write: shutdown never cuts a transaction half-way.
            with anyio.CancelScope(shield=True):
                claims = await self._cards.claim(
                    due_by=started, limit=self._concurrency, lease_seconds=self._timeout + 30
                )
            if not claims:
                return done
            async with anyio.create_task_group() as tg:
                for claimed in claims:
                    tg.start_soon(self._check, claimed, done)

    async def _check(self, claimed: Claim, done: dict[str, CardCheck]) -> None:
        manifest = claimed.manifest
        try:
            http = self._open(manifest)
        except ManifestError:
            check = CardCheck("unavailable", "credential_missing", "credential_missing")
        else:
            try:
                check = await check_card(manifest, http, deadline=self._timeout)
            finally:
                await http.aclose()
        done[manifest.alias] = check
        try:
            await self._record(manifest, check, attempt=claimed.attempt)
        except Exception:  # the lease ends and the agent is checked again
            log.exception("could not record the card check of %s", manifest.alias)

    async def report(self, manifest: AgentManifest, check: CardCheck) -> None:
        """A call found a changed card: block the agent on every replica, not only here."""
        try:
            await self._record(manifest, check, attempt=None, audited=True)
        except Exception:  # the call itself was refused already
            log.exception("could not record the changed card of %s", manifest.alias)

    async def _record(
        self,
        manifest: AgentManifest,
        check: CardCheck,
        *,
        attempt: int | None,
        audited: bool = False,
    ) -> None:
        with anyio.CancelScope(shield=True):
            change = await self._cards.record(manifest, check, attempt=attempt)
            if check.outcome == "unavailable":
                log.warning("card check of %s: no answer (%s)", manifest.alias, check.detail)
            if change is None:
                return
            if change != "blocked":
                self._audit(AuditEvent(f"registry.card_{change}", "allow", alias=manifest.alias))
            elif not audited:
                self._audit(rejection_event(manifest.alias, check.reason))
            await self._on_change()

    async def retry_now(self) -> None:
        """Check pending and blocked agents at once, e.g. after an approved change."""
        await self._cards.make_due()
        self._wake.set()

    async def run(self, poll_seconds: float) -> None:
        while True:
            try:
                await self.run_once()
            except Exception:
                log.exception("card checks failed")
            with anyio.move_on_after(poll_seconds):
                await self._wake.wait()
            self._wake = anyio.Event()
