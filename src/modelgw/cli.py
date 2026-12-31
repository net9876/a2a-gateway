"""``modelgw`` command line: check a registry, keep the database, stop something at once."""

from __future__ import annotations

import argparse
import asyncio
import getpass
import json
import sys
from datetime import UTC, date, datetime
from pathlib import Path

from modelgw.config import Settings
from modelgw.registry.eligibility import warnings
from modelgw.registry.manifests import ManifestError, load_registry
from modelgw.tokens import fetch


def _validate(root: Path, allow_fixtures: bool, today: date) -> int:
    reg = load_registry(root, allow_fixtures=allow_fixtures)
    print(
        f"ok: {len(reg.models)} models, {len(reg.deployments)} deployments, "
        f"{len(reg.profiles)} profiles, {len(reg.callers)} callers"
    )
    for line in warnings(reg, today):
        print(f"warning: {line}")
    return 0


def _drift(root: Path, accounts: list[str], allow_fixtures: bool) -> int:
    import httpx
    from azure.identity import AzureCliCredential

    from modelgw.registry.drift import ARM, compare, fetch

    reg = load_registry(root, allow_fixtures=allow_fixtures)
    token = AzureCliCredential().get_token(f"{ARM}/.default").token
    differs = False
    with httpx.Client(timeout=30) as client:
        for pair in accounts:
            endpoint, _, account = pair.partition("=")
            if endpoint not in {d.endpoint for d in reg.deployments.values()}:
                raise ValueError(f"no deployment uses the endpoint '{endpoint}'")
            for f in compare(reg, endpoint, fetch(account, token, client)):
                differs = differs or f.level == "differs"
                print(f"{f.level}: {f.deployment}: {f.text}")
    print("the registry differs from the provider" if differs else "ok: no difference")
    return 1 if differs else 0


def _serve(host: str, port: int, settings: Settings) -> int:
    import logging

    import uvicorn

    from a2agw.telemetry import configure
    from modelgw.app import create_app

    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(name)s %(message)s")
    stop = configure(service="modelgw")
    try:
        uvicorn.run(create_app(settings), host=host, port=port)
    finally:
        if stop is not None:
            stop()
    return 0


def _actor() -> str:
    try:
        return f"cli:{getpass.getuser()}"
    except Exception:
        return "cli:unknown"


async def _database(args: argparse.Namespace, settings: Settings) -> int:
    from a2agw.store.db import sessionmaker, transaction
    from modelgw.store import db
    from modelgw.store import registry as store

    engine = db.engine_for(settings)
    sessions = sessionmaker(engine)
    try:
        if args.cmd == "db":
            if args.action == "upgrade":
                await db.upgrade(engine)
            elif args.action == "prepare":
                from modelgw.store.prepare import prepare

                server = db.engine_for(settings, database="postgres")
                try:
                    created = await prepare(server, engine, args.name, args.object_id)
                finally:
                    await server.dispose()
                print(f"role {'created' if created else 'present'}")
            else:
                await db.downgrade(engine, args.revision)
            print("done")
            return 0
        if args.cmd == "manifest":
            async with sessions() as s, s.begin():
                result = await store.apply_all(
                    s,
                    settings.registry_dir,
                    actor=_actor(),
                    allow_fixtures=settings.allow_fixtures,
                )
                if args.dry_run:
                    await s.rollback()
            print("\n".join(result.changes or ["no changes"]))
            if args.dry_run and result.changes:
                print("(dry run: nothing written)")
            return 0
        async with transaction(sessions) as s:
            if args.cmd == "suspend":
                row = await store.suspend(
                    s, args.kind, args.target, reason=args.reason, actor=_actor()
                )
                out: object = store.suspension_view(row)
            elif args.cmd == "reinstate":
                out = store.suspension_view(await store.lift(s, args.id, actor=_actor()))
            elif args.cmd == "suspensions":
                out = [store.suspension_view(r) for r in await store.active(s)]
            else:
                out = await store.changes(s, args.limit)
        print(json.dumps(out, indent=2))
        return 0
    finally:
        await engine.dispose()


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="modelgw")
    sub = parser.add_subparsers(dest="cmd", required=True)
    tok = sub.add_parser("tokenizers", help="fetch the encoding files, when building an image")
    tok.add_argument("--to", type=Path, required=True)
    srv = sub.add_parser("serve", help="run the service")
    srv.add_argument("--host", default="127.0.0.1")
    srv.add_argument("--port", type=int, default=8090)
    val = sub.add_parser("validate", help="validate registry manifests")
    val.add_argument("--today", type=date.fromisoformat, default=None, help="YYYY-MM-DD")
    dri = sub.add_parser("drift", help="compare the registry with Azure, using your az sign-in")
    dri.add_argument("accounts", nargs="+", metavar="ENDPOINT=RESOURCE_ID")
    for p in (val, dri):
        p.add_argument("--registry", type=Path, default=None, help="else MODELGW_REGISTRY_DIR")
        p.add_argument("--allow-fixtures", action="store_true", help="accept made-up models")
    dba = sub.add_parser("db", help="database schema").add_subparsers(dest="action", required=True)
    dba.add_parser("upgrade", help="run the migrations")
    pre = dba.add_parser("prepare", help="as an administrator: migrations and the service's role")
    pre.add_argument("--name", required=True, help="name of the service's managed identity")
    pre.add_argument("--object-id", required=True, help="its object ID")
    down = dba.add_parser("downgrade", help="undo migrations, before older code runs")
    down.add_argument("revision")
    man = sub.add_parser("manifest", help="write MODELGW_REGISTRY_DIR to the database")
    man.add_argument("action", choices=["apply"])
    man.add_argument("--dry-run", action="store_true", help="show changes, write nothing")
    sus = sub.add_parser("suspend", help="kill switch, on all replicas within seconds")
    sus.add_argument("kind", choices=["deployment", "model", "profile", "caller"])
    sus.add_argument("target")
    sus.add_argument("--reason", required=True)
    sub.add_parser("reinstate", help="lift a suspension").add_argument("id", type=int)
    sub.add_parser("suspensions", help="active suspensions")
    chg = sub.add_parser("changes", help="recent changes, newest first")
    chg.add_argument("--limit", type=int, default=20)
    return parser


def main(argv: list[str] | None = None) -> int:
    args = _parser().parse_args(argv)
    settings = Settings()
    try:
        if args.cmd == "tokenizers":
            print("\n".join(fetch(args.to)))
            return 0
        if args.cmd == "serve":
            return _serve(args.host, args.port, settings)
        if args.cmd not in ("validate", "drift"):
            return asyncio.run(_database(args, settings))
        root = args.registry or settings.registry_dir
        fixtures = args.allow_fixtures or settings.allow_fixtures
        if args.cmd == "drift":
            return _drift(root, args.accounts, fixtures)
        return _validate(root, fixtures, args.today or datetime.now(UTC).date())
    except ManifestError as e:
        print(f"invalid: {e}", file=sys.stderr)
    except ValueError as e:
        print(f"error: {e}", file=sys.stderr)
    return 1


if __name__ == "__main__":
    sys.exit(main())
