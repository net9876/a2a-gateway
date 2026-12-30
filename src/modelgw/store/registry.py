"""The registry in the database (MGW-011, MGW-013). Same rules as the A2A Gateway's store.

``apply_all`` makes the database match the reviewed manifests: all of it or nothing, writing
only what changed, never an older release over a newer one, each change audited. The kill switch
is runtime state that Git does not hold. It only makes the gateway stricter.
"""

from __future__ import annotations

import hashlib
from collections.abc import Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import AsyncSession

from a2agw.audit.events import canonical_json
from modelgw.registry.manifests import (
    SCHEMAS,
    Documents,
    ModelRegistry,
    build_registry,
    read_documents,
)
from modelgw.store import models as m

TRANSITIONS: Mapping[str, frozenset[str]] = {
    "pending": frozenset({"approved", "retired"}),
    "approved": frozenset({"pending", "suspended", "retired"}),
    "suspended": frozenset({"approved", "retired"}),
    "retired": frozenset(),
}
KINDS: Mapping[str, str] = {
    "deployment": "deployments",
    "model": "models",
    "profile": "profiles",
    "caller": "callers",
}
"""What the kill switch can stop, and the manifests' folder."""

_LOCK = 0x41324D47  # serialises writers of several replicas on PostgreSQL ("A2MG")
_POLICY = "policy"
_VERSIONED = frozenset({"prices", "profiles", _POLICY})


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
    """Why nothing was applied: the database holds a newer release."""


@dataclass(frozen=True, slots=True)
class Snapshot:
    generation: int
    registry: ModelRegistry


def _audit(
    session: AsyncSession,
    actor: str,
    action: str,
    target: str,
    before: dict[str, Any] | None,
    after: dict[str, Any] | None,
) -> None:
    session.add(m.AdminAudit(actor=actor, action=action, target=target, before=before, after=after))


async def _state(session: AsyncSession) -> m.RegistryState:
    """The single row, locked until the transaction ends."""
    state = await session.get(m.RegistryState, 1, with_for_update=True)
    if state is None:
        raise RegistryStoreError("registry_state is missing: run modelgw db upgrade")
    return state


async def _lock(session: AsyncSession) -> None:
    if session.get_bind().dialect.name == "postgresql":
        await session.execute(text("SELECT pg_advisory_xact_lock(:k)"), {"k": _LOCK})


async def _bump(session: AsyncSession) -> None:
    state = await _state(session)
    state.generation += 1
    state.updated_at = m.utcnow()


async def generation(session: AsyncSession) -> int:
    value = await session.scalar(select(m.RegistryState.generation).where(m.RegistryState.id == 1))
    return int(value or 0)


def _check_change(kind: str, name: str, old: dict[str, Any], new: dict[str, Any]) -> None:
    if kind == "deployments" and new["state"] != old["state"]:
        allowed = TRANSITIONS[old["state"]]
        if new["state"] not in allowed:
            raise ApplyError(
                f"deployment {name}: state {old['state']} -> {new['state']} is not allowed "
                f"(allowed: {', '.join(sorted(allowed)) or 'none'})"
            )
    # Audit events name prices, profiles and the policy by version.
    if kind in _VERSIONED and new["version"] == old["version"]:
        raise ApplyError(f"{kind} {name}: a changed manifest needs a new version")


async def apply_all(
    session: AsyncSession,
    root: Path | Documents,
    *,
    actor: str,
    release: int | None = None,
    allow_fixtures: bool = False,
) -> ApplyResult:
    """Make the database match ``root``. The caller owns the transaction. Without a ``release``
    (an operator at the command line) the order is not checked."""
    docs = root if isinstance(root, Documents) else read_documents(root)
    build_registry(docs, allow_fixtures=allow_fixtures)  # everything, before any write
    await _lock(session)
    if release is not None:
        state = await _state(session)
        if release < state.release:
            return ApplyResult(
                skipped=f"registry release {release} is older than {state.release}, the last one"
            )
        state.release = release
    wanted = {
        (kind, name): doc for kind, group in docs.items.items() for name, doc in group.items()
    }
    wanted[_POLICY, _POLICY] = docs.policy
    rows = {(r.kind, r.id): r for r in await session.scalars(select(m.Manifest))}
    result = ApplyResult()

    def record(row: m.Manifest, verb: str, before: dict[str, Any] | None) -> None:
        after = None if verb == "remove" else row.doc
        _audit(session, actor, f"{row.kind}.{verb}", row.id, before, after)
        result.changes.append(f"{row.kind} {row.id}: {verb}")

    for (kind, name), doc in sorted(wanted.items()):
        digest = hashlib.sha256(canonical_json(doc).encode()).hexdigest()
        row = rows.get((kind, name))
        if row is None:
            row = m.Manifest(kind=kind, id=name, doc=doc, digest=digest)
            session.add(row)
            record(row, "create", None)
            continue
        restored = row.removed_at is not None
        if row.digest == digest and not restored:
            continue
        before = row.doc
        if row.digest != digest:
            _check_change(kind, name, before, doc)
        row.doc, row.digest, row.updated_at, row.removed_at = doc, digest, m.utcnow(), None
        record(row, "restore" if restored else "update", before)
    for key, row in sorted(rows.items()):
        if key not in wanted and row.removed_at is None:
            row.removed_at = m.utcnow()
            record(row, "remove", row.doc)
    if result.changes:
        await _bump(session)
    return result


async def load(session: AsyncSession, *, allow_fixtures: bool = False) -> Snapshot:
    """What a replica enforces: the registry with active suspensions applied."""
    gen = await generation(session)
    policy: dict[str, Any] | None = None
    items: dict[str, dict[str, dict[str, Any]]] = {kind: {} for kind in SCHEMAS}
    for row in await session.scalars(select(m.Manifest).where(m.Manifest.removed_at.is_(None))):
        if row.kind == _POLICY:
            policy = row.doc
        else:
            items[row.kind][row.id] = row.doc
    if policy is None:
        raise RegistryStoreError("the database holds no registry: run modelgw manifest apply")
    registry = build_registry(Documents(policy, items), allow_fixtures=allow_fixtures)
    stopped = frozenset((s.kind, s.target) for s in await active(session))
    return Snapshot(gen, registry.with_suspensions(stopped))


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
    await _lock(session)
    row = await session.get(m.Manifest, (KINDS[kind], target))
    if row is None or row.removed_at is not None:
        raise NotFound(f"unknown {kind} '{target}'")
    for s in await active(session):
        if (s.kind, s.target) == (kind, target):
            return s
    new = m.Suspension(kind=kind, target=target, reason=reason.strip(), actor=actor)
    session.add(new)
    await session.flush()
    _audit(session, actor, f"{kind}.suspend", target, None, suspension_view(new))
    await _bump(session)
    return new


async def lift(session: AsyncSession, suspension_id: int, *, actor: str) -> m.Suspension:
    await _lock(session)
    row = await session.get(m.Suspension, suspension_id)
    if row is None or row.lifted_at is not None:
        raise NotFound(f"no active suspension {suspension_id}")
    before = suspension_view(row)
    row.lifted_at, row.lifted_by = m.utcnow(), actor
    await session.flush()
    _audit(session, actor, f"{row.kind}.reinstate", row.target, before, suspension_view(row))
    await _bump(session)
    return row


async def changes(session: AsyncSession, limit: int = 50) -> list[dict[str, Any]]:
    """The latest changes, newest first."""
    rows = await session.scalars(select(m.AdminAudit).order_by(m.AdminAudit.id.desc()).limit(limit))
    return [
        {
            "id": r.id,
            "time": r.time.isoformat(),
            "actor": r.actor,
            "action": r.action,
            "target": r.target,
            "before": r.before,
            "after": r.after,
        }
        for r in rows
    ]
