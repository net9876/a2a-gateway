"""Audit hash chain and export (AUD-002). Port of MCP Gateway's M6e tests.

Runs on SQLite locally and on PostgreSQL in CI (A2AGW_TEST_DATABASE_URL), where the row
lock on the chain head and the append-only trigger are what these tests prove.
"""

from __future__ import annotations

import hashlib
import json
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import anyio
import pytest
from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker

from a2agw.audit.chain import (
    GAP_SCHEMA,
    GENESIS,
    SEGMENT_SCHEMA,
    AuditChainWriter,
    ChainedSink,
    link,
    verify,
)
from a2agw.audit.events import AuditEvent, MemorySink, canonical_json
from a2agw.audit.export import EXPORT_SCHEMA, DirectoryStore, export, verify_export
from a2agw.cli import main
from a2agw.store.db import make_engine, sessionmaker
from a2agw.store.models import AuditChainHead, AuditRecord
from tests.conftest import msg_v10

pytestmark = pytest.mark.req("AUD-002")

Sessions = async_sessionmaker[AsyncSession]


@pytest.fixture
def audit_sql(sql_engine: AsyncEngine) -> Sessions:
    return sessionmaker(sql_engine)


def writer(
    sessions: Sessions, *, instance: str = "r1", batch: int = 500, max_pending: int = 1000
) -> tuple[AuditChainWriter, MemorySink, list[str]]:
    inner, published = MemorySink(), list[str]()
    sink = ChainedSink(inner, max_pending=max_pending)
    return (
        AuditChainWriter(sink, sessions, instance=instance, batch=batch, publish=published.append),
        inner,
        published,
    )


def event(i: int) -> AuditEvent:
    return AuditEvent(event="a2a.call", decision="allow", request_id=str(i), method="SendMessage")


async def lines(sessions: Sessions) -> list[str]:
    async with sessions() as s:
        return list((await s.scalars(select(AuditRecord.line).order_by(AuditRecord.seq))).all())


async def tamper(sessions: Sessions, statement: str, **params: Any) -> None:
    """What someone with database access would do (the trigger is off for the moment)."""
    async with sessions() as s, s.begin():
        pg = sessions.kw["bind"].dialect.name == "postgresql"
        if pg:
            await s.execute(text("ALTER TABLE audit_record DISABLE TRIGGER USER"))
        await s.execute(text(statement), params)
        if pg:
            await s.execute(text("ALTER TABLE audit_record ENABLE TRIGGER USER"))


async def append(sessions: Sessions, count: int, start: int = 0) -> list[str]:
    w, _, published = writer(sessions)
    for i in range(start, start + count):
        w.sink(event(i))
    assert await w.flush() == count
    return published


async def forge(sessions: Sessions, seq: int) -> None:
    """Change the line at ``seq`` and recompute every hash and the head: the database
    alone no longer shows it."""
    stored, previous = await lines(sessions), GENESIS
    stored[seq - 1] = stored[seq - 1].replace('"allow"', '"deny"')
    for n, line in enumerate(stored, start=1):
        previous = link(previous, line)
        await tamper(
            sessions,
            "UPDATE audit_record SET line = :line, hash = :hash WHERE seq = :seq",
            line=line,
            hash=previous,
            seq=n,
        )
    async with sessions() as s, s.begin():
        head = await s.get(AuditChainHead, 1)
        assert head is not None
        head.hash = previous
    assert (await verify(sessions)).ok


def soon() -> datetime:
    return datetime.now(UTC) + timedelta(seconds=5)


def manifest(root: Path, last_seq: int) -> dict[str, Any]:
    return json.loads((root / "manifests" / f"{last_seq:012d}.json").read_text())


# --- chain ---------------------------------------------------------------------------


async def test_chain_links_the_exact_log_lines(audit_sql: Sessions) -> None:
    w, inner, published = writer(audit_sql)
    for i in range(3):
        w.sink(event(i))
    assert w.sink.pending == 3 and len(inner.events) == 3  # the log is not delayed

    assert await w.flush() == 3
    stored = await lines(audit_sql)
    assert stored == [e.to_json() for e in inner.events]

    expected = GENESIS
    for line in stored:
        expected = link(expected, line)
    report = await verify(audit_sql)
    assert report.ok and report.checked == 3 and report.last_hash == expected

    segment = json.loads(published[-1])
    assert segment["schema"] == SEGMENT_SCHEMA
    assert (segment["first_seq"], segment["last_seq"], segment["hash"]) == (1, 3, expected)
    assert await w.flush() == 0 and len(published) == 1


async def test_two_replicas_append_to_one_chain(audit_sql: Sessions) -> None:
    a, _, _ = writer(audit_sql, instance="replica-a", batch=7)
    b, _, _ = writer(audit_sql, instance="replica-b", batch=7)
    for i in range(60):
        (a if i % 2 else b).sink(event(i))

    with anyio.fail_after(30):
        while a.sink.pending or b.sink.pending:  # SQLite may refuse one of two writers
            async with anyio.create_task_group() as tg:
                tg.start_soon(a.flush)
                tg.start_soon(b.flush)

    report = await verify(audit_sql)
    assert report.ok, report.problem
    assert report.checked == 60
    async with audit_sql() as s:
        seqs = list((await s.scalars(select(AuditRecord.seq).order_by(AuditRecord.seq))).all())
        instances = set((await s.scalars(select(AuditRecord.instance))).all())
    assert seqs == list(range(1, 61))
    assert instances == {"replica-a", "replica-b"}


async def test_changed_or_removed_records_are_found(audit_sql: Sessions) -> None:
    await append(audit_sql, 5)
    await tamper(
        audit_sql,
        'UPDATE audit_record SET line = replace(line, \'"decision":"allow"\', '
        '\'"decision":"deny"\') WHERE seq = 3',
    )
    report = await verify(audit_sql)
    assert not report.ok
    assert report.last_seq == 2 and "seq 3" in (report.problem or "")

    await tamper(audit_sql, "DELETE FROM audit_record WHERE seq = 3")
    report = await verify(audit_sql)
    assert not report.ok and "seq 3 missing" in (report.problem or "")


async def test_a_rewritten_chain_fails_against_its_anchor(audit_sql: Sessions) -> None:
    """Rewriting every later hash hides the change from the database alone; the head
    already published in a segment line still exposes it."""
    anchor = json.loads((await append(audit_sql, 4))[-1])
    await forge(audit_sql, 2)
    report = await verify(audit_sql, anchors=[(anchor["last_seq"], anchor["hash"])])
    assert not report.ok and "anchor" in (report.problem or "")


async def test_records_cannot_be_changed_on_postgresql(audit_sql: Sessions) -> None:
    if audit_sql.kw["bind"].dialect.name != "postgresql":
        pytest.skip("the append-only trigger exists on PostgreSQL only")
    await append(audit_sql, 1)
    for statement in (
        "UPDATE audit_record SET line = 'x'",
        "DELETE FROM audit_record",
        "TRUNCATE audit_record",
    ):
        with pytest.raises(Exception, match="append-only"):
            async with audit_sql() as s, s.begin():
                await s.execute(text(statement))
    assert (await verify(audit_sql)).ok


async def test_lines_wait_in_order_while_the_database_is_down(
    audit_sql: Sessions, tmp_path: Path
) -> None:
    w, inner, published = writer(audit_sql)
    broken = make_engine(f"sqlite+aiosqlite:///{tmp_path / 'missing' / 'x.db'}")
    good, w.sessions = w.sessions, sessionmaker(broken)
    for i in range(3):
        w.sink(event(i))
    assert await w.flush() == 0
    assert w.failures == 1 and w.sink.pending == 3 and not published
    w.sink(event(3))
    await broken.dispose()

    w.sessions = good
    assert await w.flush() == 4
    assert await lines(audit_sql) == [e.to_json() for e in inner.events]


async def test_overflow_leaves_an_explicit_gap(audit_sql: Sessions) -> None:
    w, inner, _ = writer(audit_sql, max_pending=2)
    for i in range(5):
        w.sink(event(i))
    assert len(inner.events) == 5 and w.sink.pending == 2 and w.sink.dropped == 3

    await w.flush()
    stored = [json.loads(x) for x in await lines(audit_sql)]
    assert stored[0]["schema"] == GAP_SCHEMA and stored[0]["dropped"] == 3
    assert [x["request_id"] for x in stored[1:]] == ["0", "1"]
    assert (await verify(audit_sql)).ok


# --- export --------------------------------------------------------------------------


async def test_export_continues_from_the_last_manifest(audit_sql: Sessions, tmp_path: Path) -> None:
    store = DirectoryStore(tmp_path)
    await append(audit_sql, 3)
    past = datetime.now(UTC) - timedelta(days=1)
    nothing = await export(audit_sql, store, cutoff=past)
    assert nothing.ok and nothing.exported == 0 and nothing.manifest is None

    first = await export(audit_sql, store, cutoff=soon(), instance="job")
    assert first.ok and (first.first_seq, first.last_seq, first.exported) == (1, 3, 3)
    await append(audit_sql, 2, start=3)
    second = await export(audit_sql, store, cutoff=soon())
    assert second.ok and (second.first_seq, second.last_seq) == (4, 5)
    assert (await export(audit_sql, store, cutoff=soon())).exported == 0

    m1, m2 = manifest(tmp_path, 3), manifest(tmp_path, 5)
    assert m1["schema"] == EXPORT_SCHEMA and m1["prev_hash"] == GENESIS
    assert m1["instance"] == "job" and m2["prev_hash"] == m1["last_hash"]
    assert m2["last_hash"] == (await verify(audit_sql)).last_hash

    report = await verify_export(store)
    assert report.ok, report.problem
    assert (report.manifests, report.checked) == (2, 5)


async def test_a_chain_rewritten_after_an_export_is_refused(
    audit_sql: Sessions, tmp_path: Path
) -> None:
    store = DirectoryStore(tmp_path)
    await append(audit_sql, 3)
    assert (await export(audit_sql, store, cutoff=soon())).ok
    await forge(audit_sql, 2)
    await append(audit_sql, 1, start=3)

    result = await export(audit_sql, store, cutoff=soon())
    assert not result.ok and "differs from the last export at seq 3" in (result.problem or "")
    assert (await verify_export(store)).ok


async def test_verify_export_finds_changed_or_missing_files(
    audit_sql: Sessions, tmp_path: Path
) -> None:
    store = DirectoryStore(tmp_path)
    for start in (0, 2, 4):
        await append(audit_sql, 2, start=start)
        assert (await export(audit_sql, store, cutoff=soon())).ok
    assert (await verify_export(store)).ok

    seg = tmp_path / manifest(tmp_path, 4)["segment"]
    original = seg.read_bytes()
    seg.write_bytes(original.replace(b'\\"allow\\"', b'\\"deny\\"', 1))
    report = await verify_export(store)
    assert not report.ok and "SHA-256" in (report.problem or "") and report.last_seq == 2

    m = manifest(tmp_path, 4)
    m["segment_sha256"] = hashlib.sha256(seg.read_bytes()).hexdigest()
    (tmp_path / "manifests" / f"{4:012d}.json").write_text(canonical_json(m))
    report = await verify_export(store)
    assert not report.ok and "hash mismatch at seq 3" in (report.problem or "")

    seg.write_bytes(original)
    (tmp_path / "manifests" / f"{4:012d}.json").unlink()
    report = await verify_export(store)
    assert not report.ok and "does not continue" in (report.problem or "")


async def test_audit_commands(
    audit_sql: Sessions,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    seg = json.loads((await append(audit_sql, 4))[-1])
    url = audit_sql.kw["bind"].url.render_as_string(hide_password=False)
    monkeypatch.setenv("A2AGW_DATABASE_URL", url)
    target = str(tmp_path / "export")

    def run(*argv: str) -> tuple[int, dict[str, Any]]:
        code = main(list(argv))
        return code, json.loads(capsys.readouterr().out)

    code, out = await anyio.to_thread.run_sync(
        lambda: run("audit", "verify", "--anchor", f"4:{seg['hash']}")
    )
    assert code == 0 and out["checked"] == 4
    code, out = await anyio.to_thread.run_sync(
        lambda: run("audit", "verify", "--anchor", f"2:{'f' * 64}")
    )
    assert code == 1 and not out["ok"]
    code, out = await anyio.to_thread.run_sync(
        lambda: run("audit", "export", "--to", target, "--cutoff", soon().isoformat())
    )
    assert code == 0 and out["exported"] == 4
    code, out = await anyio.to_thread.run_sync(lambda: run("audit", "verify-export", target))
    assert code == 0 and out["checked"] == 4

    await forge(audit_sql, 2)
    code, out = await anyio.to_thread.run_sync(lambda: run("audit", "verify", "--export", target))
    assert code == 1 and "anchor" in out["problem"]


async def test_gateway_calls_land_in_the_chain(harness: Any, sql_engine: AsyncEngine) -> None:
    sessions = sessionmaker(sql_engine)
    chained = ChainedSink(MemorySink())
    w = AuditChainWriter(chained, sessions, publish=lambda _line: None)
    h = await harness(audit=chained)
    await h.rpc("echo", "SendMessage", msg_v10("chained"))
    card = await h.gw.get("/agents/echo/.well-known/agent-card.json", headers=h.headers("caller-c"))
    assert card.status_code == 404
    assert await w.flush() >= 2
    events = [json.loads(x) for x in await lines(sessions)]
    assert [e["event"] for e in events][-2:] == ["a2a.call", "access.denied"]
    assert all("chained" not in json.dumps(e) for e in events)  # no message content
    assert (await verify(sessions)).ok
