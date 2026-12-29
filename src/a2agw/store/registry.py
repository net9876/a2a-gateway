"""Registry in the database (M2e: REG-006, REG-007). Port of MCP Gateway ``store/apply.py``
and ``store/admin.py``.

Approval is a reviewed, merged pull request to ``registry/`` (owner decision 2026-12-15).
``apply_all`` makes the database match those manifests:

- Atomic: one transaction; any refused change aborts all of it.
- Idempotent: an unchanged registry writes nothing, adds no audit rows and keeps the
  generation.
- State transitions are checked (``TRANSITIONS``). An agent new to the database may start in
  any state, so a rebuild from Git works. A removed agent manifest retires the agent (row
  kept) until a manifest names it again; a removed caller is deleted.
- Ordered (ADR 0008): a registry with a lower ``release`` than the database has seen is not
  applied, so an old revision that wakes up during a rollout cannot undo the new one.
- Every change goes to ``admin_audit`` with actor, before and after state.

The kill switch (``suspend``/``lift``) is runtime state that Git does not hold. It only
makes the gateway stricter, so the admin API may use it without a pull request.
"""

from __future__ import annotations

import hashlib
from collections.abc import Mapping
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any, Literal

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from a2agw.audit.events import canonical_json
from a2agw.registry.manifests import (
    Documents,
    Registry,
    Suspensions,
    build_registry,
    read_documents,
)
from a2agw.store import cards
from a2agw.store import models as m
from a2agw.store.changes import audit_change, bump, lock_registry

TRANSITIONS: Mapping[str, frozenset[str]] = {
    "pending": frozenset({"approved", "retired"}),
    "approved": frozenset({"pending", "suspended", "retired"}),
    "suspended": frozenset({"approved", "retired"}),
    "retired": frozenset(),
}

SuspensionKind = Literal["agent", "caller"]
KINDS: tuple[SuspensionKind, ...] = ("agent", "caller")


class RegistryStoreError(ValueError):
    pass


class ApplyError(RegistryStoreError):
    pass


class NotFound(RegistryStoreError):
    pass


@dataclass
class ApplyResult:
    changes: list[str] = field(default_factory=list[str])
    skipped: str | None = None
    """Why nothing was applied: the database holds a newer registry release."""

    @property
    def changed(self) -> bool:
        return bool(self.changes)


@dataclass(frozen=True, slots=True)
class Snapshot:
    """What a replica enforces: the registry with active suspensions applied."""

    generation: int
    registry: Registry


def manifest_hash(doc: Mapping[str, Any]) -> str:
    return hashlib.sha256(canonical_json(dict(doc)).encode()).hexdigest()


async def generation(session: AsyncSession) -> int:
    value = await session.scalar(select(m.RegistryState.generation).where(m.RegistryState.id == 1))
    return int(value or 0)


async def _claim_release(session: AsyncSession, release: int) -> int | None:
    """Record ``release`` as applied. Returns the newer release if there is one."""
    state = await session.get(m.RegistryState, 1, with_for_update=True)
    if state is None:
        session.add(m.RegistryState(id=1, generation=0, release=release, updated_at=m.utcnow()))
        await session.flush()
        return None
    if release < state.release:
        return state.release
    state.release = release
    return None


async def apply_all(
    session: AsyncSession,
    root: Path | Documents,
    *,
    actor: str,
    lock: bool = False,
    release: int | None = None,
) -> ApplyResult:
    """Make the database match the manifests under ``root``. The caller owns the
    transaction; ``lock`` takes a PostgreSQL advisory lock for start-up applies. With a
    ``release``, an older registry than the last one applied changes nothing; without one
    (an operator at the CLI) the order is not checked."""
    docs = root if isinstance(root, Documents) else read_documents(root)
    build_registry(docs)  # full validation, cross-file checks included, before any write
    if lock:
        await lock_registry(session)
    if release is not None and (newer := await _claim_release(session, release)) is not None:
        return ApplyResult(
            skipped=f"registry release {release} is older than {newer}, the last one applied"
        )
    result = ApplyResult()
    await _apply_callers(session, docs.callers, actor, result)
    await _apply_agents(session, docs.agents, actor, result)
    await _apply_tasks(session, docs.tasks, actor, result)
    await cards.ensure(session, m.utcnow())  # REG-009: check new and changed cards next
    if result.changed:
        await bump(session)
    return result


def _caller_view(row: m.RegistryCaller) -> dict[str, Any]:
    return {"manifest_hash": row.manifest_hash, "manifest": row.manifest}


def _agent_view(row: m.RegistryAgent) -> dict[str, Any]:
    return {"state": row.state, "manifest_hash": row.manifest_hash, "manifest": row.manifest}


async def _apply_callers(
    session: AsyncSession, docs: dict[str, dict[str, Any]], actor: str, result: ApplyResult
) -> None:
    rows = {r.name: r for r in (await session.scalars(select(m.RegistryCaller))).all()}
    for name, doc in sorted(docs.items()):
        digest = manifest_hash(doc)
        row = rows.get(name)
        if row is not None and row.manifest_hash == digest:
            continue
        before = _caller_view(row) if row is not None else None
        if row is None:
            row = m.RegistryCaller(name=name, manifest=doc, manifest_hash=digest)
            session.add(row)
        else:
            row.manifest, row.manifest_hash, row.updated_at = doc, digest, m.utcnow()
        await session.flush()
        verb = "create" if before is None else "update"
        audit_change(session, actor, f"caller.{verb}", name, before, _caller_view(row))
        result.changes.append(f"caller {name}: {verb}d")
    for name, row in sorted(rows.items()):
        if name not in docs:
            audit_change(session, actor, "caller.delete", name, _caller_view(row), None)
            await session.delete(row)
            result.changes.append(f"caller {name}: deleted (manifest removed)")


async def _apply_tasks(
    session: AsyncSession, docs: dict[str, dict[str, Any]], actor: str, result: ApplyResult
) -> None:
    """Task policies (ADR 0016). A changed or removed policy ends the grants made under it:
    they name its digest, which is compared on every use."""
    rows = {r.task: r for r in (await session.scalars(select(m.RegistryTask))).all()}

    def view(row: m.RegistryTask) -> dict[str, Any]:
        return {"manifest_hash": row.manifest_hash, "manifest": row.manifest}

    for name, doc in sorted(docs.items()):
        digest = manifest_hash(doc)
        row = rows.get(name)
        if row is not None and row.manifest_hash == digest:
            continue
        before = view(row) if row is not None else None
        if row is None:
            row = m.RegistryTask(task=name, manifest=doc, manifest_hash=digest)
            session.add(row)
        else:
            if doc["version"] == row.manifest["version"]:
                raise ApplyError(f"task {name}: a changed policy needs a new version")
            row.manifest, row.manifest_hash, row.updated_at = doc, digest, m.utcnow()
        await session.flush()
        verb = "create" if before is None else "update"
        audit_change(session, actor, f"task.{verb}", name, before, view(row))
        result.changes.append(f"task {name}: {verb}d")
    for name, row in sorted(rows.items()):
        if name not in docs:
            audit_change(session, actor, "task.delete", name, view(row), None)
            await session.delete(row)
            result.changes.append(f"task {name}: deleted (policy removed)")


async def _retired_by_absence(session: AsyncSession, alias: str) -> bool:
    """Whether the agent was retired because its manifest was missing, not by a manifest
    that says ``state: retired``. The append-only change history tells the two apart."""
    last = await session.scalar(
        select(m.AdminAudit.action)
        .where(m.AdminAudit.target == alias, m.AdminAudit.action.startswith("agent."))
        .order_by(m.AdminAudit.id.desc())
        .limit(1)
    )
    return last == "agent.retire"


async def _apply_agents(
    session: AsyncSession, docs: dict[str, dict[str, Any]], actor: str, result: ApplyResult
) -> None:
    rows = {r.alias: r for r in (await session.scalars(select(m.RegistryAgent))).all()}
    for alias, doc in sorted(docs.items()):
        digest = manifest_hash(doc)
        state = str(doc["state"])
        row = rows.get(alias)
        if row is not None and row.manifest_hash == digest:
            continue
        if row is None:
            row = m.RegistryAgent(alias=alias, state=state, manifest=doc, manifest_hash=digest)
            session.add(row)
            await session.flush()
            audit_change(session, actor, "agent.create", alias, None, _agent_view(row))
            result.changes.append(f"agent {alias}: created ({state})")
            continue
        restored = row.state == "retired" != state and await _retired_by_absence(session, alias)
        if not restored and row.state != state and state not in TRANSITIONS[row.state]:
            allowed = ", ".join(sorted(TRANSITIONS[row.state])) or "none"
            raise ApplyError(
                f"agent {alias}: state {row.state} -> {state} is not allowed (allowed: {allowed})"
            )
        before = _agent_view(row)
        row.state, row.manifest, row.manifest_hash = state, doc, digest
        row.revision += 1
        row.updated_at = m.utcnow()
        await session.flush()
        if restored:
            audit_change(session, actor, "agent.restore", alias, before, _agent_view(row))
            result.changes.append(f"agent {alias}: restored ({state})")
        elif before["state"] != state:
            audit_change(session, actor, "agent.state", alias, before, _agent_view(row))
            result.changes.append(f"agent {alias}: {before['state']} -> {state}")
        else:
            audit_change(session, actor, "agent.update", alias, before, _agent_view(row))
            result.changes.append(f"agent {alias}: updated")
    for alias, row in sorted(rows.items()):
        if alias in docs or row.state == "retired":
            continue
        before = _agent_view(row)
        row.state = "retired"
        row.manifest = {**row.manifest, "state": "retired"}
        row.manifest_hash = manifest_hash(row.manifest)
        row.revision += 1
        row.updated_at = m.utcnow()
        await session.flush()
        audit_change(session, actor, "agent.retire", alias, before, _agent_view(row))
        result.changes.append(f"agent {alias}: retired (manifest removed)")


async def load(session: AsyncSession) -> Snapshot:
    """The registry as stored, with verified cards and active suspensions applied."""
    gen = await generation(session)
    agents = {r.alias: dict(r.manifest) for r in (await session.scalars(select(m.RegistryAgent)))}
    callers = {r.name: dict(r.manifest) for r in (await session.scalars(select(m.RegistryCaller)))}
    # A retired agent may name callers that were removed since; it is never reachable.
    for doc in agents.values():
        if doc.get("state") == "retired":
            doc["allowed_callers"] = [c for c in doc.get("allowed_callers", []) if c in callers]
    tasks = {r.task: dict(r.manifest) for r in (await session.scalars(select(m.RegistryTask)))}
    registry = build_registry(Documents(agents=agents, callers=callers, tasks=tasks))
    rows = await active(session)
    suspended = Suspensions(
        agents=frozenset(s.target for s in rows if s.kind == "agent"),
        callers=frozenset(s.target for s in rows if s.kind == "caller"),
    )
    registry = replace(registry, cards=await cards.entries(session, registry.agents))
    return Snapshot(generation=gen, registry=registry.with_suspensions(suspended))


# --- Kill switch ---------------------------------------------------------------------------


def suspension_view(s: m.Suspension) -> dict[str, Any]:
    return {
        "id": s.id,
        "kind": s.kind,
        "target": s.target,
        "reason": s.reason,
        "actor": s.actor,
        "created_at": s.created_at.isoformat(),
        "lifted_at": s.lifted_at.isoformat() if s.lifted_at else None,
        "lifted_by": s.lifted_by,
    }


async def active(session: AsyncSession) -> list[m.Suspension]:
    rows = await session.scalars(
        select(m.Suspension).where(m.Suspension.lifted_at.is_(None)).order_by(m.Suspension.id)
    )
    return list(rows)


async def suspend(
    session: AsyncSession, kind: str, target: str, *, reason: str, actor: str
) -> m.Suspension:
    """Idempotent: an active suspension of the same target is returned as it is."""
    if kind not in KINDS:
        raise RegistryStoreError(f"kind must be one of {', '.join(KINDS)}")
    if not reason.strip():
        raise RegistryStoreError("a reason is required")
    model = m.RegistryAgent.alias if kind == "agent" else m.RegistryCaller.name
    if await session.scalar(select(func.count()).where(model == target)) == 0:
        raise NotFound(f"unknown {kind} '{target}'")
    for s in await active(session):
        if (s.kind, s.target) == (kind, target):
            return s
    row = m.Suspension(kind=kind, target=target, reason=reason.strip(), actor=actor)
    session.add(row)
    await session.flush()
    audit_change(session, actor, f"{kind}.suspend", target, None, suspension_view(row))
    await bump(session)
    return row


async def lift(session: AsyncSession, suspension_id: int, *, actor: str) -> m.Suspension:
    row = await session.get(m.Suspension, suspension_id)
    if row is None or row.lifted_at is not None:
        raise NotFound(f"no active suspension {suspension_id}")
    before = suspension_view(row)
    row.lifted_at = m.utcnow()
    row.lifted_by = actor
    await session.flush()
    audit_change(session, actor, f"{row.kind}.reinstate", row.target, before, suspension_view(row))
    await bump(session)
    return row


def change_view(row: m.AdminAudit) -> dict[str, Any]:
    return {
        "id": row.id,
        "time": row.time.isoformat(),
        "actor": row.actor,
        "action": row.action,
        "target": row.target,
        "before": row.before,
        "after": row.after,
    }


async def changes(session: AsyncSession, limit: int = 50) -> list[m.AdminAudit]:
    rows = await session.scalars(select(m.AdminAudit).order_by(m.AdminAudit.id.desc()).limit(limit))
    return list(rows)


async def agents(session: AsyncSession) -> list[m.RegistryAgent]:
    return list(await session.scalars(select(m.RegistryAgent).order_by(m.RegistryAgent.alias)))
