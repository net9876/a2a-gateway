"""Daily export of the audit hash chain to immutable storage (AUD-002).

Each run exports the chain records not yet exported whose ``recorded_at`` is before the
cutoff (by default the start of the current UTC day), as two write-once blobs::

    segments/<first_seq>-<last_seq>.jsonl   one record per line: seq, recorded_at,
                                            instance, line, hash
    manifests/<last_seq>.json               a2agw.audit-export/1: range, prev_hash,
                                            last_hash, segment name and SHA-256

Seq numbers are zero-padded to 12 digits, so names sort in chain order. Each export
continues from the last manifest: it first checks that the database still holds that
manifest's hash at its last seq, so a database chain rewritten after an export no
longer exports. :func:`verify_export` re-checks the whole export without the database.

The target here is a local directory whose files are created exclusively. In Azure (M4)
it becomes a blob container with a time-based retention policy (WORM): blobs can be read
and created, never changed or deleted while retained.
"""

from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass
from datetime import UTC, datetime, time
from pathlib import Path
from typing import Any, Protocol, cast
from urllib.parse import urlsplit

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from a2agw.audit.chain import GENESIS, instance_name, link
from a2agw.audit.events import canonical_json
from a2agw.store.models import AuditRecord

EXPORT_SCHEMA = "a2agw.audit-export/1"
SEGMENTS = "segments/"
MANIFESTS = "manifests/"


class ExportError(Exception):
    """The export target refused a request or holds something unexpected."""


class BlobExists(ExportError):
    """A write-once name is already taken."""


class ExportStore(Protocol):
    async def names(self, prefix: str) -> list[str]: ...
    async def read(self, name: str) -> bytes: ...
    async def create(self, name: str, data: bytes, content_type: str) -> None: ...
    async def aclose(self) -> None: ...


class DirectoryStore:
    """A local directory (tests, local runs). Files are created exclusively."""

    def __init__(self, root: Path) -> None:
        self.root = root

    async def names(self, prefix: str) -> list[str]:
        folder = self.root / prefix
        if not folder.is_dir():
            return []
        return sorted(prefix + p.name for p in folder.iterdir() if p.is_file())

    async def read(self, name: str) -> bytes:
        return (self.root / name).read_bytes()

    async def create(self, name: str, data: bytes, content_type: str) -> None:
        path = self.root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        try:
            with path.open("xb") as f:
                f.write(data)
        except FileExistsError:
            raise BlobExists(name) from None

    async def aclose(self) -> None:
        return None


def store_from(target: str) -> ExportStore:
    """A local directory. The Azure blob container target (WORM) arrives with M4."""
    if urlsplit(target).scheme in ("http", "https"):
        raise ExportError("blob storage export targets arrive with the Azure deployment (M4)")
    return DirectoryStore(Path(target))


def _padded(seq: int) -> str:
    return f"{seq:012d}"


def _sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _iso(value: datetime) -> str:
    if value.tzinfo is None:  # SQLite returns naive UTC
        value = value.replace(tzinfo=UTC)
    return value.astimezone(UTC).isoformat(timespec="milliseconds").replace("+00:00", "Z")


def start_of_day(now: datetime | None = None) -> datetime:
    now = now or datetime.now(UTC)
    return datetime.combine(now.astimezone(UTC).date(), time(0), tzinfo=UTC)


async def _manifests(store: ExportStore) -> list[str]:
    return [n for n in await store.names(MANIFESTS) if n.endswith(".json")]


async def _read_manifest(store: ExportStore, name: str) -> dict[str, Any]:
    try:
        parsed: Any = json.loads(await store.read(name))
    except ValueError:
        raise ExportError(f"{name} is not JSON") from None
    if not isinstance(parsed, dict):
        raise ExportError(f"{name} is not an {EXPORT_SCHEMA} manifest")
    doc = cast("dict[str, Any]", parsed)
    if doc.get("schema") != EXPORT_SCHEMA:
        raise ExportError(f"{name} is not an {EXPORT_SCHEMA} manifest")
    missing = _MANIFEST_KEYS - doc.keys()
    if missing:
        raise ExportError(f"{name} lacks {', '.join(sorted(missing))}")
    return doc


_MANIFEST_KEYS = frozenset(
    {"first_seq", "last_seq", "prev_hash", "last_hash", "segment", "segment_sha256"}
)


@dataclass(frozen=True, slots=True)
class ExportResult:
    ok: bool
    exported: int
    first_seq: int
    last_seq: int
    last_hash: str
    manifest: str | None = None
    problem: str | None = None


async def export(
    sessions: async_sessionmaker[AsyncSession],
    store: ExportStore,
    *,
    cutoff: datetime | None = None,
    instance: str | None = None,
) -> ExportResult:
    """Export the records before ``cutoff`` that follow the last manifest."""
    cutoff = cutoff or start_of_day()
    names = await _manifests(store)
    if names:
        last = await _read_manifest(store, names[-1])
        done, previous = int(last["last_seq"]), str(last["last_hash"])
    else:
        done, previous = 0, GENESIS

    def result(problem: str | None = None) -> ExportResult:
        """Nothing written: the export still ends at the last manifest."""
        return ExportResult(problem is None, 0, done + 1, done, previous, None, problem)

    async with sessions() as s:
        if done:
            stored = await s.scalar(select(AuditRecord.hash).where(AuditRecord.seq == done))
            if stored is None:
                return result(f"seq {done} of the last export is not in the database")
            if stored != previous:
                return result(f"database chain differs from the last export at seq {done}")
        # Contiguous range: everything after the last export up to the newest record
        # appended before the cutoff (replica clocks may disagree by a little).
        end = await s.scalar(
            select(func.max(AuditRecord.seq)).where(
                AuditRecord.seq > done, AuditRecord.recorded_at < cutoff
            )
        )
        if end is None:
            return result()
        rows = (
            await s.execute(
                select(
                    AuditRecord.seq,
                    AuditRecord.recorded_at,
                    AuditRecord.instance,
                    AuditRecord.line,
                    AuditRecord.hash,
                )
                .where(AuditRecord.seq > done, AuditRecord.seq <= end)
                .order_by(AuditRecord.seq)
            )
        ).all()

    body: list[str] = []
    current, expect = previous, done + 1
    for seq, recorded_at, inst, line, stored in rows:
        if seq != expect:
            return result(f"seq {expect} missing (next is {seq})")
        current = link(current, line)
        if current != stored:
            return result(f"hash mismatch at seq {seq}: line or hash changed")
        body.append(
            canonical_json(
                {
                    "seq": seq,
                    "recorded_at": _iso(recorded_at),
                    "instance": inst,
                    "line": line,
                    "hash": stored,
                }
            )
        )
        expect += 1
    if expect <= end:
        return result(f"records {expect}..{end} missing")

    first, last = done + 1, end
    segment = f"{SEGMENTS}{_padded(first)}-{_padded(last)}.jsonl"
    data = ("\n".join(body) + "\n").encode()
    try:
        await store.create(segment, data, "application/x-ndjson")
    except BlobExists:
        # A run that stopped between the two writes: the same records are acceptable.
        if await store.read(segment) != data:
            return result(f"{segment} exists with different content")
    manifest = f"{MANIFESTS}{_padded(last)}.json"
    doc = {
        "schema": EXPORT_SCHEMA,
        "first_seq": first,
        "last_seq": last,
        "count": len(body),
        "prev_hash": previous,
        "last_hash": current,
        "segment": segment,
        "segment_sha256": _sha256(data),
        "cutoff": _iso(cutoff),
        "exported_at": _iso(datetime.now(UTC)),
        "instance": instance or instance_name(),
    }
    await store.create(manifest, canonical_json(doc).encode(), "application/json")
    return ExportResult(True, len(body), first, last, current, manifest)


@dataclass(frozen=True, slots=True)
class ExportReport:
    ok: bool
    manifests: int
    checked: int
    last_seq: int
    last_hash: str
    problem: str | None = None


async def verify_export(store: ExportStore) -> ExportReport:
    """Recompute every exported record and manifest from the genesis hash."""
    names = await _manifests(store)
    previous, done, checked, count = GENESIS, 0, 0, 0

    def report(problem: str | None = None) -> ExportReport:
        return ExportReport(problem is None, count, checked, done, previous, problem)

    for name in names:
        try:
            m = await _read_manifest(store, name)
        except ExportError as exc:
            return report(str(exc))
        if int(m["first_seq"]) != done + 1 or m["prev_hash"] != previous:
            return report(f"{name} does not continue the previous export (seq {done})")
        try:
            data = await store.read(str(m["segment"]))
        except Exception:
            return report(f"{name}: segment {m['segment']} unreadable")
        if _sha256(data) != m["segment_sha256"]:
            return report(f"{m['segment']} does not match its manifest (SHA-256)")
        for raw in data.decode().splitlines():
            try:
                rec = json.loads(raw)
                seq, line, stored = int(rec["seq"]), str(rec["line"]), str(rec["hash"])
            except (ValueError, KeyError, TypeError):
                return report(f"{m['segment']}: unreadable record after seq {done}")
            if seq != done + 1:
                return report(f"{m['segment']}: seq {done + 1} missing")
            computed = link(previous, line)
            if computed != stored:
                return report(f"hash mismatch at seq {seq}: line or hash changed")
            previous, done, checked = computed, seq, checked + 1
        if done != int(m["last_seq"]) or previous != m["last_hash"]:
            return report(f"{name}: range or last hash does not match its segment")
        count += 1
    return report()


async def export_anchors(store: ExportStore) -> list[tuple[int, str]]:
    """(last_seq, last_hash) of every manifest: anchors for :func:`chain.verify`."""
    found: list[tuple[int, str]] = []
    for name in await _manifests(store):
        m = await _read_manifest(store, name)
        found.append((int(m["last_seq"]), str(m["last_hash"])))
    return found
