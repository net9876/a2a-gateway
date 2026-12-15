"""Tamper-evident audit: a hash chain in the registry database (AUD-002).

Every audit line still goes to stdout at once .
:class:`ChainedSink` also queues the exact same line, and :class:`AuditChainWriter`
appends queued lines in batches to one chain shared by all replicas::

    hash[n] = SHA-256(hash[n-1] + "\\n" + line[n]),   hash[0] = 64 zeros

Writers append under a row lock on ``audit_chain_head``; ``seq`` is the primary key, so
two writers can never fork the chain. After each batch the writer prints a segment line
(``a2agw.audit-segment/1``: last seq and hash) to stdout, which puts the chain head into
a second, independent store: rewriting the database chain no longer matches it.

If the database is down, lines wait in memory and are retried in order. Beyond
``max_pending`` new lines are only counted, and the next batch starts with a
``a2agw.audit-gap/1`` record that says how many are missing (they are still in stdout).
"""

from __future__ import annotations

import hashlib
import logging
import os
import socket
import sys
from collections import deque
from collections.abc import Callable, Iterable
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any

import anyio
from sqlalchemy import insert, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from a2agw.audit.events import AuditEvent, AuditSink, canonical_json
from a2agw.store.db import transaction
from a2agw.store.models import AuditChainHead, AuditRecord

log = logging.getLogger("a2agw.audit.chain")

GENESIS = "0" * 64
HEAD_ID = 1
SEGMENT_SCHEMA = "a2agw.audit-segment/1"
GAP_SCHEMA = "a2agw.audit-gap/1"


def link(previous: str, line: str) -> str:
    return hashlib.sha256(f"{previous}\n{line}".encode()).hexdigest()


def instance_name() -> str:
    return os.environ.get("CONTAINER_APP_REPLICA_NAME") or socket.gethostname()


def _now() -> str:
    return datetime.now(UTC).isoformat(timespec="milliseconds").replace("+00:00", "Z")


def _print_line(line: str) -> None:
    print(line, file=sys.stdout, flush=True)


class ChainedSink:
    """Passes every event to ``inner`` and queues its JSON line for the chain writer."""

    def __init__(self, inner: AuditSink, *, max_pending: int = 100_000) -> None:
        self.inner = inner
        self.max_pending = max_pending
        self.dropped = 0
        self._pending: deque[str] = deque()

    def __call__(self, event: AuditEvent) -> None:
        self.inner(event)
        if len(self._pending) >= self.max_pending:
            self.dropped += 1
            return
        self._pending.append(event.to_json())

    @property
    def pending(self) -> int:
        return len(self._pending)

    def take(self, limit: int) -> list[str]:
        lines: list[str] = []
        if self.dropped:
            gap = {"schema": GAP_SCHEMA, "dropped": self.dropped, "time": _now()}
            lines.append(canonical_json(gap))
            self.dropped = 0
        while self._pending and len(lines) < limit:
            lines.append(self._pending.popleft())
        return lines

    def put_back(self, lines: list[str]) -> None:
        """A failed append: the lines go back to the front, in order."""
        self._pending.extendleft(reversed(lines))


@dataclass(frozen=True, slots=True)
class Segment:
    first_seq: int
    last_seq: int
    hash: str


async def append(
    sessions: async_sessionmaker[AsyncSession], lines: list[str], *, instance: str
) -> Segment:
    """Append ``lines`` to the chain in one transaction."""
    async with transaction(sessions) as s:
        head = (
            await s.execute(
                select(AuditChainHead).where(AuditChainHead.id == HEAD_ID).with_for_update()
            )
        ).scalar_one()
        seq, current = head.seq, head.hash
        first = seq + 1
        now = datetime.now(UTC)
        rows: list[dict[str, Any]] = []
        for line in lines:
            seq += 1
            current = link(current, line)
            rows.append(
                {
                    "seq": seq,
                    "recorded_at": now,
                    "instance": instance,
                    "line": line,
                    "hash": current,
                }
            )
        await s.execute(insert(AuditRecord), rows)
        head.seq, head.hash = seq, current
    return Segment(first, seq, current)


class AuditChainWriter:
    """Moves queued lines from a :class:`ChainedSink` into the chain (one per replica)."""

    def __init__(
        self,
        sink: ChainedSink,
        sessions: async_sessionmaker[AsyncSession],
        *,
        instance: str | None = None,
        batch: int = 500,
        publish: Callable[[str], Any] | None = None,
    ) -> None:
        self.sink = sink
        self.sessions = sessions
        self.instance = instance or instance_name()
        self.batch = batch
        self.publish: Callable[[str], Any] = publish or _print_line
        self.failures = 0

    async def flush(self) -> int:
        """Append everything queued; on a database error keep it for the next attempt."""
        written = 0
        while lines := self.sink.take(self.batch):
            try:
                segment = await append(self.sessions, lines, instance=self.instance)
            except Exception as exc:
                self.sink.put_back(lines)
                self.failures += 1
                log.warning(
                    "audit chain append failed (%s); %d line(s) pending",
                    type(exc).__name__,
                    self.sink.pending,
                )
                return written
            written += len(lines)
            self.publish(
                canonical_json(
                    {
                        "schema": SEGMENT_SCHEMA,
                        "instance": self.instance,
                        "first_seq": segment.first_seq,
                        "last_seq": segment.last_seq,
                        "count": len(lines),
                        "hash": segment.hash,
                        "time": _now(),
                    }
                )
            )
        return written

    async def _shielded_flush(self, limit: float) -> None:
        # Shielded: shutdown never cancels a half-finished database call.
        with anyio.CancelScope(shield=True), anyio.move_on_after(limit):
            await self.flush()

    async def run(self, interval: float) -> None:
        try:
            while True:
                await anyio.sleep(interval)
                await self._shielded_flush(max(interval, 5.0) * 3)
        finally:
            await self._shielded_flush(10.0)  # what is still queued at shutdown


@dataclass(frozen=True, slots=True)
class ChainReport:
    ok: bool
    checked: int
    first_seq: int
    last_seq: int
    last_hash: str
    problem: str | None = None


async def verify(
    sessions: async_sessionmaker[AsyncSession],
    *,
    from_seq: int = 1,
    anchors: Iterable[tuple[int, str]] = (),
    chunk: int = 5000,
) -> ChainReport:
    """Recompute the chain from ``from_seq`` up to the head read at the start.

    ``anchors`` are (seq, hash) pairs from elsewhere, e.g. segment lines in Log Analytics
    or an export manifest; each one in range must match.
    """
    expected_anchors = dict(anchors)
    async with sessions() as s:
        head = await s.get(AuditChainHead, HEAD_ID)
        if head is None:
            return ChainReport(False, 0, from_seq, 0, GENESIS, "no chain head")
        end, head_hash = head.seq, head.hash
        if from_seq <= 1:
            from_seq, previous = 1, GENESIS
        else:
            found = await s.scalar(select(AuditRecord.hash).where(AuditRecord.seq == from_seq - 1))
            if found is None:
                return ChainReport(
                    False, 0, from_seq, from_seq - 1, GENESIS, f"seq {from_seq - 1} missing"
                )
            previous = found
        expect, checked = from_seq, 0

        def report(problem: str | None = None) -> ChainReport:
            return ChainReport(problem is None, checked, from_seq, expect - 1, previous, problem)

        while expect <= end:
            rows = (
                await s.execute(
                    select(AuditRecord.seq, AuditRecord.line, AuditRecord.hash)
                    .where(AuditRecord.seq >= expect, AuditRecord.seq <= end)
                    .order_by(AuditRecord.seq)
                    .limit(chunk)
                )
            ).all()
            if not rows:
                return report(f"records {expect}..{end} missing")
            for seq, line, stored in rows:
                if seq != expect:
                    return report(f"seq {expect} missing (next is {seq})")
                computed = link(previous, line)
                if computed != stored:
                    return report(f"hash mismatch at seq {seq}: line or hash changed")
                anchor = expected_anchors.get(seq)
                if anchor is not None and anchor != computed:
                    return report(f"seq {seq} does not match the external anchor")
                previous, expect, checked = computed, expect + 1, checked + 1
        if previous != head_hash and end >= from_seq:
            return report("chain head does not match the last record")
    return report()
