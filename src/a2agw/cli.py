"""``a2agw`` command line: serve, validate manifests, compute card pins."""

from __future__ import annotations

import argparse
import asyncio
import logging
import sys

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
    from datetime import UTC, datetime, timedelta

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
    args = parser.parse_args(argv)
    if args.cmd == "serve":
        return _serve(args)
    if args.cmd == "validate":
        return _validate(args)
    if args.cmd == "db":
        return asyncio.run(_db_upgrade())
    if args.cmd == "tasks":
        return asyncio.run(_prune(args.days))
    return asyncio.run(_pin(args.alias))


if __name__ == "__main__":
    raise SystemExit(main())
