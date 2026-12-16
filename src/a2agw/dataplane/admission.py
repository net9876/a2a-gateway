"""Shared admission: rates, concurrency and per-root budgets across replicas (BUD-001,
BUD-002, DLG-002). Ported from MCP Gateway ``dataplane/admission.py`` (its ADR 0011).

One call to :meth:`AdmissionStore.admit` checks every scope that applies to a request and
debits all of them, or none. Each scope can carry:

- **rates**: token buckets (capacity = ``count``, refilled continuously), stored as GCRA:
  one "theoretical arrival time" per counter;
- **concurrency**: leases, one per admitted call, held under a lease ID until
  :meth:`AdmissionStore.release`, or until their TTL if the replica died;
- **budget**: a hard count over the scope's whole life (a delegation root), forgotten after
  ``budget_expires`` (epoch seconds). Added here for root-task budgets (BUD-001).

A counter's key includes its rate, so two different rates on one scope are two counters and
both must pass.

Back ends: memory (one replica only) and PostgreSQL / SQLite through SQLAlchemy. A store
failure raises :class:`AdmissionUnavailable`; the gateway then refuses the call.
"""

from __future__ import annotations

import math
import time
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from typing import Literal, Protocol

import anyio
from sqlalchemy import Table, bindparam, delete, func, select, update
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from a2agw.dataplane.limits import Rate
from a2agw.store.models import AdmissionCounter, AdmissionLease

_EPS = 1e-9

# State of one counter: (a, b). Rates: a = theoretical arrival time, b unused.
# Budgets: a = expiry (epoch seconds), b = units used.
State = tuple[float, float]
BUDGET_PREFIX = "b|"


@dataclass(frozen=True)
class Scope:
    """One thing being limited, e.g. ``Scope("caller", ("agent:client-a",), ...)``."""

    kind: str  # caller | agent | root | fanout
    key: tuple[str, ...]
    rates: tuple[Rate, ...] = ()
    concurrency: int | None = None  # calls in flight at once
    budget: int | None = None  # calls over the scope's life
    budget_expires: float = 0.0  # epoch seconds; the budget is forgotten after

    @property
    def active(self) -> bool:
        return bool(self.rates) or self.concurrency is not None or self.budget is not None


@dataclass(frozen=True)
class Refusal:
    kind: Literal["rate", "concurrency", "budget"]
    scope: str
    key: str
    limit: str  # "2/min", "4 in flight", "256 calls"
    retry_after_seconds: float


class AdmissionUnavailable(Exception):
    """The shared store could not be reached; nothing was admitted."""


@dataclass(frozen=True)
class _Counter:
    id: str
    scope: Scope
    rate: Rate | None = None
    cap: int = 0
    lease: bool = False
    expires: float = 0.0  # budgets only

    @property
    def limit(self) -> str:
        if self.rate is not None:
            return str(self.rate)
        if self.lease:
            return f"{self.cap} in flight"
        return f"{self.cap} calls"

    @property
    def kind(self) -> Literal["rate", "concurrency", "budget"]:
        return "rate" if self.rate is not None else "concurrency" if self.lease else "budget"


def _counters(scopes: Sequence[Scope]) -> list[_Counter]:
    out: list[_Counter] = []
    for s in scopes:
        base = "/".join(s.key)
        for r in s.rates:
            out.append(_Counter(f"r|{base}|{r}", s, rate=r))
        if s.budget is not None:
            out.append(
                _Counter(f"{BUDGET_PREFIX}{base}", s, cap=s.budget, expires=s.budget_expires)
            )
        if s.concurrency is not None:
            out.append(_Counter(f"c|{base}", s, cap=s.concurrency, lease=True))
    # Sorted, de-duplicated ids: the SQL back end locks rows in this order (no deadlocks).
    unique = {c.id: c for c in out}
    return [unique[k] for k in sorted(unique)]


def _round_up(seconds: float) -> float:
    return math.ceil(max(seconds, 0.0) * 10) / 10


# A concurrency refusal cannot know when a slot frees up; this is the hint it gives.
CONCURRENCY_RETRY_SECONDS = 1.0


def evaluate(
    counters: Sequence[_Counter],
    state: dict[str, State],
    weight: int,
    now: float,
    inflight: Mapping[str, int] | None = None,
) -> tuple[Refusal | None, dict[str, State]]:
    """Pure admission decision. Returns a refusal, or the new state of every rate and
    quota counter. ``inflight`` holds the live leases per concurrency counter; a call takes
    one slot whatever its weight."""
    new: dict[str, State] = {}
    refused: list[tuple[_Counter, float]] = []
    for c in counters:
        old = state.get(c.id)
        if c.lease:
            if (inflight or {}).get(c.id, 0) + 1 > c.cap:
                refused.append((c, CONCURRENCY_RETRY_SECONDS))
        elif c.rate is not None:
            interval = c.rate.seconds / c.rate.count
            tat = max(old[0] if old else now, now) + weight * interval
            wait = tat - now - c.rate.seconds
            if wait > _EPS:
                refused.append((c, wait if weight <= c.rate.count else c.rate.seconds))
            new[c.id] = (tat, 0.0)
        else:  # budget: never refills; forgotten once expired
            used = old[1] if old and old[0] > now else 0.0
            expires = max(old[0], c.expires) if old and old[0] > now else c.expires
            if used + weight > c.cap:
                refused.append((c, max(expires - now, 1.0)))
            new[c.id] = (expires, used + weight)
    if refused:
        first = refused[0][0]
        return (
            Refusal(
                kind=first.kind,
                scope=first.scope.kind,
                key="/".join(first.scope.key),
                limit=first.limit,
                retry_after_seconds=_round_up(max(w for _, w in refused)),
            ),
            {},
        )
    return None, new


class AdmissionStore(Protocol):
    async def admit(
        self,
        scopes: Sequence[Scope],
        weight: int = 1,
        *,
        lease_id: str | None = None,
        lease_ttl: float = 300.0,
    ) -> Refusal | None:
        """Check and debit every scope, or none. Scopes with a concurrency limit need a
        ``lease_id``; the lease is held until :meth:`release` or ``lease_ttl`` seconds."""
        ...

    async def release(self, lease_id: str) -> None:
        """Free every slot held under ``lease_id``. Idempotent: a second call does nothing."""
        ...

    async def aclose(self) -> None: ...


def _need_lease_id(counters: Sequence[_Counter], lease_id: str | None) -> None:
    if lease_id is None and any(c.lease for c in counters):
        raise ValueError("a concurrency limit needs a lease_id")


@dataclass
class MemoryAdmissionStore:
    """Per-process counters. Correct only with one data-plane replica (ADR 0011)."""

    clock: Callable[[], float] = time.time
    max_keys: int = 100_000
    _state: dict[str, State] = field(default_factory=dict[str, State])
    # counter id -> {lease id: expires at}
    _leases: dict[str, dict[str, float]] = field(default_factory=dict[str, dict[str, float]])

    async def admit(
        self,
        scopes: Sequence[Scope],
        weight: int = 1,
        *,
        lease_id: str | None = None,
        lease_ttl: float = 300.0,
    ) -> Refusal | None:
        counters = _counters(scopes)
        _need_lease_id(counters, lease_id)
        now = self.clock()
        inflight: dict[str, int] = {}
        for c in counters:
            if c.lease:
                held = self._leases.setdefault(c.id, {})
                for k in [k for k, exp in held.items() if exp <= now]:
                    del held[k]
                inflight[c.id] = len(held)
        refusal, new = evaluate(counters, self._state, weight, now, inflight)
        if refusal is None:
            if len(self._state) + len(new) > self.max_keys:
                self._state.clear()  # crude memory bound; counters restart
            self._state.update(new)
            for c in counters:
                if c.lease:
                    assert lease_id is not None
                    self._leases[c.id][lease_id] = now + lease_ttl
        return refusal

    async def release(self, lease_id: str) -> None:
        for held in self._leases.values():
            held.pop(lease_id, None)

    async def aclose(self) -> None:
        return None


# The Core table: a plain executemany for the counter update, without ORM bulk rules.
_COUNTER: Table = AdmissionCounter.__table__  # pyright: ignore[reportAssignmentType]


class SqlAdmissionStore:
    """Table ``admission_counter``; one transaction per admission, rows locked in key order."""

    def __init__(
        self,
        sessions: async_sessionmaker[AsyncSession],
        *,
        clock: Callable[[], float] = time.time,
        timeout_seconds: float = 2.0,
    ) -> None:
        self._sessions = sessions
        self._clock = clock
        self._timeout = timeout_seconds

    async def admit(
        self,
        scopes: Sequence[Scope],
        weight: int = 1,
        *,
        lease_id: str | None = None,
        lease_ttl: float = 300.0,
    ) -> Refusal | None:
        counters = _counters(scopes)
        if not counters:
            return None
        _need_lease_id(counters, lease_id)
        try:
            with anyio.fail_after(self._timeout):
                return await self._admit(counters, weight, lease_id, lease_ttl)
        except (SQLAlchemyError, OSError, TimeoutError) as exc:
            raise AdmissionUnavailable(type(exc).__name__) from exc

    async def prune(self, now: float | None = None) -> int:
        """Delete expired budget counters and leases (retention; ``a2agw tasks prune``)."""
        now = self._clock() if now is None else now
        async with self._sessions.begin() as db:
            budgets = await db.execute(
                delete(AdmissionCounter).where(
                    AdmissionCounter.key.startswith(BUDGET_PREFIX), AdmissionCounter.a < now
                )
            )
            leases = await db.execute(delete(AdmissionLease).where(AdmissionLease.expires_at < now))
        return int(budgets.rowcount or 0) + int(leases.rowcount or 0)  # pyright: ignore[reportAttributeAccessIssue]

    async def release(self, lease_id: str) -> None:
        try:
            with anyio.fail_after(self._timeout):
                async with self._sessions.begin() as db:
                    await db.execute(
                        delete(AdmissionLease).where(AdmissionLease.lease_id == lease_id)
                    )
        except (SQLAlchemyError, OSError, TimeoutError) as exc:
            raise AdmissionUnavailable(type(exc).__name__) from exc

    async def _admit(
        self, counters: list[_Counter], weight: int, lease_id: str | None, lease_ttl: float
    ) -> Refusal | None:
        """Round trips per admission (NFR-PERF-001): BEGIN, one upsert that creates missing
        counters and locks all of them, one lease count (concurrency only), the writes,
        COMMIT. Expired leases are deleted only when the count finds some."""
        ids = [c.id for c in counters]
        lease_ids = [c.id for c in counters if c.lease]
        async with self._sessions.begin() as db:
            insert = _insert_for(db.get_bind().dialect.name)
            # ON CONFLICT DO UPDATE locks an existing row like SELECT ... FOR UPDATE, and the
            # VALUES are in sorted key order, so the lock order (no deadlocks) is unchanged.
            stmt = insert(AdmissionCounter).values([{"key": k, "a": None, "b": 0.0} for k in ids])
            locked = await db.execute(
                stmt.on_conflict_do_update(
                    index_elements=["key"], set_={"key": stmt.excluded.key}
                ).returning(AdmissionCounter.key, AdmissionCounter.a, AdmissionCounter.b)
            )
            state = {k: (a, b) for k, a, b in locked.all() if a is not None}
            # The clock is read after the locks are held, so time never runs backwards
            # between two admissions of the same counter.
            now = self._clock()
            inflight: dict[str, int] = {}
            if lease_ids:
                # The counter rows locked above serialise every admission to these
                # concurrency counters, so counting and inserting leases cannot race.
                live = AdmissionLease.expires_at > now
                counted = await db.execute(
                    select(
                        AdmissionLease.counter_key,
                        func.count().filter(live),
                        func.count().filter(~live),
                    )
                    .where(AdmissionLease.counter_key.in_(lease_ids))
                    .group_by(AdmissionLease.counter_key)
                )
                expired = False
                for k, n_live, n_expired in counted.all():
                    inflight[k] = int(n_live)
                    expired = expired or n_expired > 0
                if expired:  # a replica died or a release failed: rare
                    await db.execute(
                        delete(AdmissionLease).where(
                            AdmissionLease.counter_key.in_(lease_ids),
                            AdmissionLease.expires_at <= now,
                        )
                    )
            refusal, new = evaluate(counters, state, weight, now, inflight)
            if refusal is None:
                if new:  # one executemany
                    await db.execute(
                        update(_COUNTER)
                        .where(_COUNTER.c.key == bindparam("k"))
                        .values(a=bindparam("na"), b=bindparam("nb")),
                        [{"k": k, "na": a, "nb": b} for k, (a, b) in new.items()],
                    )
                if lease_ids:
                    assert lease_id is not None
                    await db.execute(
                        insert(AdmissionLease).values(
                            [
                                {
                                    "counter_key": k,
                                    "lease_id": lease_id,
                                    "expires_at": now + lease_ttl,
                                }
                                for k in lease_ids
                            ]
                        )
                    )
            return refusal

    async def aclose(self) -> None:
        return None


def _insert_for(dialect: str):  # type: ignore[no-untyped-def]
    if dialect == "postgresql":
        from sqlalchemy.dialects.postgresql import insert
    else:
        from sqlalchemy.dialects.sqlite import insert
    return insert


@dataclass(frozen=True)
class TrafficLimits:
    """The gateway's limits (settings). ``None`` turns one off."""

    caller_rate: Rate | None = None
    caller_concurrency: int | None = None
    agent_rate: Rate | None = None
    agent_concurrency: int | None = None
    root_call_budget: int | None = None
    root_fanout: int | None = None
    lease_seconds: float = 900.0

    def scopes(
        self, caller_key: str, alias: str, root: str | None, depth: int, root_expires: float
    ) -> list[Scope]:
        """Scopes for one call to ``alias``. Child calls (depth above one) of a root also
        count against the root's fan-out (DLG-002); every call of a root against its
        budget (BUD-001)."""
        scopes = [
            Scope(
                "caller",
                ("caller", caller_key),
                rates=(self.caller_rate,) if self.caller_rate else (),
                concurrency=self.caller_concurrency,
            ),
            Scope(
                "agent",
                ("agent", alias),
                rates=(self.agent_rate,) if self.agent_rate else (),
                concurrency=self.agent_concurrency,
            ),
        ]
        if root is not None:
            scopes.append(
                Scope(
                    "root",
                    ("root", root),
                    budget=self.root_call_budget,
                    budget_expires=root_expires,
                )
            )
            if depth > 1:
                scopes.append(Scope("fanout", ("fanout", root), concurrency=self.root_fanout))
        return [s for s in scopes if s.active]
