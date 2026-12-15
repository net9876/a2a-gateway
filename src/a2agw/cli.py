"""``a2agw`` command line: serve, validate manifests, compute card pins."""

from __future__ import annotations

import argparse
import asyncio
import json
import logging
import sys
from datetime import UTC, datetime

import httpx

from a2agw.config import Settings
from a2agw.registry.cards import card_pin
from a2agw.registry.manifests import ManifestError, load_registry


def _serve(args: argparse.Namespace) -> int:
    import uvicorn

    from a2agw.app import create_app

    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(name)s %(message)s")
    uvicorn.run(create_app(Settings()), host=args.host, port=args.port)
    return 0


def _validate(_args: argparse.Namespace) -> int:
    try:
        reg = load_registry(Settings().registry_dir)
    except ManifestError as e:
        print(f"invalid: {e}", file=sys.stderr)
        return 1
    print(f"ok: {len(reg.agents)} agents, {len(reg.callers)} callers")
    return 0


async def _pin(alias: str) -> int:
    reg = load_registry(Settings().registry_dir)
    agent = reg.agents.get(alias)
    if agent is None:
        print(f"unknown agent {alias}", file=sys.stderr)
        return 1
    async with httpx.AsyncClient(timeout=10, follow_redirects=False) as client:
        resp = await client.get(agent.card_url)
        resp.raise_for_status()
        pin = card_pin(resp.json())
    status = "unchanged" if pin == agent.card_sha256 else "CHANGED: owner approval needed"
    print(f"{alias}: card_sha256: {pin} ({status})")
    return 0


def _database_url() -> str:
    url = Settings().database_url
    if not url:
        raise SystemExit("set A2AGW_DATABASE_URL")
    return url


async def _db_upgrade() -> int:
    from a2agw.store.db import make_engine, upgrade

    engine = make_engine(_database_url())
    try:
        await upgrade(engine)
    finally:
        await engine.dispose()
    print("database is at the latest revision")
    return 0


async def _prune(days: int | None) -> int:
    from datetime import timedelta

    from a2agw.store.db import make_engine
    from a2agw.tasks.sql import SqlOwnershipStore

    keep = days if days is not None else Settings().task_retention_days
    engine = make_engine(_database_url())
    try:
        removed = await SqlOwnershipStore(engine).prune(datetime.now(UTC) - timedelta(days=keep))
    finally:
        await engine.dispose()
    print(f"removed {removed} ownership records older than {keep} days")
    return 0


def _anchor(value: str) -> tuple[int, str]:
    seq, _, digest = value.partition(":")
    if not seq.isdigit() or len(digest) != 64:
        raise argparse.ArgumentTypeError(
            "expected SEQ:SHA256HEX, e.g. a segment line's last_seq:hash"
        )
    return int(seq), digest.lower()


def _export_dir(value: str | None) -> str:
    target = value or Settings().audit_export_dir
    if not target:
        raise SystemExit("set A2AGW_AUDIT_EXPORT_DIR or pass the export directory")
    return target


def _report(out: dict[str, object]) -> int:
    print(json.dumps(out, indent=2))
    return 0 if out["ok"] else 1


async def _audit(args: argparse.Namespace) -> int:
    """Verify the audit hash chain, export it, or verify an export (AUD-002)."""
    from dataclasses import asdict

    from a2agw.audit.chain import verify
    from a2agw.audit.export import (
        ExportError,
        export,
        export_anchors,
        store_from,
        verify_export,
    )
    from a2agw.store.db import make_engine, sessionmaker

    try:
        if args.action == "verify-export":
            store = store_from(_export_dir(args.source))
            try:
                return _report(asdict(await verify_export(store)))
            finally:
                await store.aclose()
        engine = make_engine(_database_url())
        try:
            if args.action == "verify":
                anchors = list(args.anchor)
                if args.export:
                    store = store_from(args.export)
                    try:
                        anchors += await export_anchors(store)
                    finally:
                        await store.aclose()
                report = await verify(sessionmaker(engine), from_seq=args.from_seq, anchors=anchors)
                return _report(asdict(report))
            cutoff = None
            if args.cutoff:
                cutoff = datetime.fromisoformat(args.cutoff.replace("Z", "+00:00"))
                if cutoff.tzinfo is None:
                    cutoff = cutoff.replace(tzinfo=UTC)
            store = store_from(_export_dir(args.to))
            try:
                return _report(asdict(await export(sessionmaker(engine), store, cutoff=cutoff)))
            finally:
                await store.aclose()
        finally:
            await engine.dispose()
    except ExportError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="a2agw")
    sub = parser.add_subparsers(dest="cmd", required=True)
    serve = sub.add_parser("serve", help="run the gateway")
    serve.add_argument("--host", default="127.0.0.1")
    serve.add_argument("--port", type=int, default=8080)
    sub.add_parser("validate", help="validate registry manifests")
    pin = sub.add_parser("pin", help="fetch an agent's card and print its pin (REG-006)")
    pin.add_argument("alias")
    db = sub.add_parser("db", help="database commands")
    db.add_argument("action", choices=["upgrade"])
    tasks = sub.add_parser("tasks", help="ownership store maintenance")
    tasks.add_argument("action", choices=["prune"])
    tasks.add_argument("--days", type=int, default=None, help="keep this many days")
    audit = sub.add_parser("audit", help="audit hash chain (AUD-002)")
    aud = audit.add_subparsers(dest="action", required=True)
    av = aud.add_parser("verify", help="recompute the hash chain in the database")
    av.add_argument("--from-seq", type=int, default=1)
    av.add_argument(
        "--anchor",
        type=_anchor,
        action="append",
        default=[],
        help="SEQ:HASH that must match (from a segment line or an export manifest)",
    )
    av.add_argument("--export", default=None, metavar="DIR", help="also match this export")
    ae = aud.add_parser("export", help="export the chain up to the cutoff (write-once files)")
    ae.add_argument("--to", default=None, metavar="DIR", help="else A2AGW_AUDIT_EXPORT_DIR")
    ae.add_argument("--cutoff", default=None, help="ISO time; default: start of the UTC day")
    ax = aud.add_parser("verify-export", help="recompute an export from its files alone")
    ax.add_argument("source", nargs="?", default=None, metavar="DIR")
    args = parser.parse_args(argv)
    if args.cmd == "serve":
        return _serve(args)
    if args.cmd == "validate":
        return _validate(args)
    if args.cmd == "db":
        return asyncio.run(_db_upgrade())
    if args.cmd == "audit":
        return asyncio.run(_audit(args))
    if args.cmd == "tasks":
        return asyncio.run(_prune(args.days))
    return asyncio.run(_pin(args.alias))


if __name__ == "__main__":
    raise SystemExit(main())
