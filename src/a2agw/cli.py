"""``a2agw`` command line: serve, validate manifests, compute card pins."""

from __future__ import annotations

import argparse
import asyncio
import json
import logging
import sys
from datetime import UTC, datetime

import httpx
from a2a.client.card_resolver import parse_agent_card

from a2agw.config import Settings
from a2agw.registry.cards import card_pin
from a2agw.registry.manifests import ManifestError, Registry, load_registry
from a2agw.registry.signatures import SignatureRejected, verify_card


def _serve(args: argparse.Namespace) -> int:
    import uvicorn

    from a2agw.app import create_app

    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(name)s %(message)s")
    uvicorn.run(create_app(Settings()), host=args.host, port=args.port)
    return 0


def _delegation_public_key() -> int:
    """What the MCP gateway needs to check this gateway's limits (ADR 0015)."""
    from a2agw.identity.on_behalf_of import DelegationSigner

    settings = Settings()
    if settings.delegation_key is None:
        print("set A2AGW_DELEGATION_KEY", file=sys.stderr)
        return 1
    signer = DelegationSigner(
        settings.delegation_key.get_secret_value(), key_id=settings.delegation_key_id, issuer=""
    )
    print(json.dumps({settings.delegation_key_id: signer.public_key()}))
    return 0


def _validate(_args: argparse.Namespace) -> int:
    try:
        reg = load_registry(Settings().registry_dir)
    except ManifestError as e:
        print(f"invalid: {e}", file=sys.stderr)
        return 1
    tasks = f", {len(reg.tasks)} task policies" if reg.tasks else ""
    print(f"ok: {len(reg.agents)} agents, {len(reg.callers)} callers{tasks}")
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
        card_json = resp.json()
    pin = card_pin(card_json)
    if agent.card_keys:  # REG-008: never offer a pin for a card its owner did not sign
        try:
            kid = verify_card(parse_agent_card(dict(card_json)), agent.card_keys)
        except SignatureRejected as e:
            print(f"{alias}: {e.code}: do not approve this card", file=sys.stderr)
            return 1
        print(f"{alias}: signature valid (kid {kid})")
    status = (
        "unchanged"
        if pin == agent.card_sha256
        else "CHANGED: approve by updating card_sha256 in a pull request, then manifest apply"
    )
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


async def _db_downgrade(revision: str) -> int:
    from a2agw.store.db import downgrade, make_engine

    engine = make_engine(_database_url())
    try:
        await downgrade(engine, revision)
    finally:
        await engine.dispose()
    print(f"database is at revision {revision}")
    return 0


async def _cards(args: argparse.Namespace) -> int:
    """Verified Agent Cards (REG-009): state, review of a changed card, checks on demand."""
    from a2agw.audit.events import log_sink
    from a2agw.dataplane.downstream import default_http_client_factory, open_client
    from a2agw.dataplane.revalidate import CardChecker, SqlCards
    from a2agw.store import cards
    from a2agw.store.db import make_engine, sessionmaker

    settings = Settings()
    engine = make_engine(_database_url())
    sessions = sessionmaker(engine)
    try:
        if args.action == "show":
            async with sessions() as s:
                detail = await cards.detail(s, args.alias)
            if detail is None:
                print(f"no card state for agent {args.alias}", file=sys.stderr)
                return 1
            print(json.dumps(detail, indent=2))
            return 0
        if args.action == "check":
            store = SqlCards(
                sessions,
                cards.Schedule(
                    revalidate_seconds=settings.card_revalidate_seconds,
                    retry_min_seconds=settings.card_retry_min_seconds,
                    retry_max_seconds=settings.card_retry_max_seconds,
                ),
            )
            factory = default_http_client_factory(
                settings.request_timeout_seconds, settings.connect_timeout_seconds
            )

            async def nothing() -> None:  # the gateway replicas poll the generation
                return None

            checker = CardChecker(
                store,
                lambda m: open_client(m, factory),
                log_sink,
                nothing,
                timeout=settings.card_check_timeout_seconds,
                concurrency=settings.card_check_concurrency,
            )
            await store.make_due(verified=args.all)
            await checker.run_once()
        async with sessions() as s:
            states = await cards.states(s)
        print(json.dumps(states, indent=2))
        failed = [a for a, c in states.items() if c["status"] != "verified" or c["last_error"]]
        return 1 if args.action == "check" and failed else 0
    finally:
        await engine.dispose()


def _no_registry() -> Registry:
    return Registry(agents={}, callers={})


async def _grants(args: argparse.Namespace) -> int:
    """Task grant trees (ADR 0016): review one, end a task or a branch."""
    from a2agw.store.db import make_engine, sessionmaker
    from a2agw.taskgrants.service import GrantError, TaskGrants

    engine = make_engine(_database_url())
    grants = TaskGrants(sessionmaker(engine), None, _no_registry)
    try:
        if args.action == "show":
            out: object = await grants.tree(args.id)
        else:
            ended = await grants.revoke(args.id, actor=_cli_actor(), reason=args.reason)
            out = {"revoked": ended}
        print(json.dumps(out, indent=2))
        return 0
    except GrantError as exc:
        print(f"error: {exc.code}", file=sys.stderr)
        return 1
    finally:
        await engine.dispose()


async def _prune(days: int | None) -> int:
    from datetime import timedelta

    from a2agw.dataplane.admission import SqlAdmissionStore
    from a2agw.store.db import make_engine, sessionmaker
    from a2agw.taskgrants.service import TaskGrants
    from a2agw.tasks.sql import SqlOwnershipStore

    keep = days if days is not None else Settings().task_retention_days
    engine = make_engine(_database_url())
    try:
        removed = await SqlOwnershipStore(engine).prune(datetime.now(UTC) - timedelta(days=keep))
        expired = await SqlAdmissionStore(sessionmaker(engine)).prune()
        roots = await TaskGrants(sessionmaker(engine), None, _no_registry).prune(keep)
    finally:
        await engine.dispose()
    print(f"removed {removed} ownership records older than {keep} days")
    print(f"removed {roots} task grant trees that expired more than {keep} days ago")
    print(f"removed {expired} expired admission budgets and leases")
    return 0


def _cli_actor() -> str:
    import getpass

    try:
        return f"cli:{getpass.getuser()}"
    except Exception:
        return "cli:unknown"


async def _registry(args: argparse.Namespace) -> int:
    """Registry in the database (REG-007): apply, kill switch, change history."""
    from a2agw.registry.manifests import ManifestError
    from a2agw.store import registry as store
    from a2agw.store.db import make_engine, sessionmaker, transaction

    engine = make_engine(_database_url())
    sessions = sessionmaker(engine)
    actor = _cli_actor()
    try:
        if args.cmd == "manifest":
            async with sessions() as s:
                async with s.begin():
                    result = await store.apply_all(
                        s, Settings().registry_dir, actor=actor, lock=True
                    )
                    if args.dry_run:
                        await s.rollback()
            for line in result.changes or ["no changes"]:
                print(line)
            if args.dry_run and result.changed:
                print("(dry run: nothing written)")
            elif result.changed:
                print("(a running gateway checks new cards now, or run: a2agw cards check)")
            return 0
        if args.cmd == "suspend":
            async with transaction(sessions) as s:
                row = await store.suspend(
                    s, args.kind, args.target, reason=args.reason, actor=actor
                )
                out: object = store.suspension_view(row)
        elif args.cmd == "reinstate":
            async with transaction(sessions) as s:
                out = store.suspension_view(await store.lift(s, args.id, actor=actor))
        elif args.cmd == "suspensions":
            async with sessions() as s:
                out = [store.suspension_view(r) for r in await store.active(s)]
        else:
            async with sessions() as s:
                out = [store.change_view(r) for r in await store.changes(s, args.limit)]
        print(json.dumps(out, indent=2))
        return 0
    except (store.RegistryStoreError, ManifestError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1
    finally:
        await engine.dispose()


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
    key = sub.add_parser("delegation-key", help="signing key of A2A-Gateway-Delegation (ADR 0015)")
    key.add_argument("action", choices=["public"], help="print {key ID: public key}")
    db = sub.add_parser("db", help="database commands")
    dba = db.add_subparsers(dest="action", required=True)
    dba.add_parser("upgrade", help="run the migrations")
    down = dba.add_parser("downgrade", help="undo migrations, before older code runs")
    down.add_argument("revision", help="revision to go back to, e.g. 0005")
    card = sub.add_parser("cards", help="verified Agent Cards (REG-009)")
    cda = card.add_subparsers(dest="action", required=True)
    cda.add_parser("status", help="verification state of every agent's card")
    chk = cda.add_parser(
        "check", help="check cards that are due; exit code 1 if any is not verified"
    )
    chk.add_argument("--all", action="store_true", help="also cards that were verified recently")
    shw = cda.add_parser("show", help="approved card, changed card and history, for review")
    shw.add_argument("alias")
    tasks = sub.add_parser("tasks", help="ownership store maintenance")
    tasks.add_argument("action", choices=["prune"])
    tasks.add_argument("--days", type=int, default=None, help="keep this many days")
    grants = sub.add_parser("grants", help="task grants (ADR 0016)")
    gra = grants.add_subparsers(dest="action", required=True)
    gsh = gra.add_parser("show", help="the grant tree of a task")
    gsh.add_argument("id", help="root ID")
    grv = gra.add_parser("revoke", help="end a task (root ID) or one branch (grant ID)")
    grv.add_argument("id")
    grv.add_argument("--reason", required=True)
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
    manifest = sub.add_parser("manifest", help="registry database (REG-007)")
    manifest.add_argument("action", choices=["apply"])
    manifest.add_argument("--dry-run", action="store_true", help="show changes, write nothing")
    sus = sub.add_parser("suspend", help="kill switch: refuse an agent or a caller everywhere")
    sus.add_argument("kind", choices=["agent", "caller"])
    sus.add_argument("target", help="agent alias or caller name")
    sus.add_argument("--reason", required=True)
    rein = sub.add_parser("reinstate", help="lift a suspension")
    rein.add_argument("id", type=int)
    sub.add_parser("suspensions", help="list active suspensions")
    chg = sub.add_parser("changes", help="recent registry and kill-switch changes")
    chg.add_argument("--limit", type=int, default=20)
    args = parser.parse_args(argv)
    if args.cmd in ("manifest", "suspend", "reinstate", "suspensions", "changes"):
        return asyncio.run(_registry(args))
    if args.cmd == "serve":
        return _serve(args)
    if args.cmd == "validate":
        return _validate(args)
    if args.cmd == "delegation-key":
        return _delegation_public_key()
    if args.cmd == "db":
        if args.action == "downgrade":
            return asyncio.run(_db_downgrade(args.revision))
        return asyncio.run(_db_upgrade())
    if args.cmd == "cards":
        return asyncio.run(_cards(args))
    if args.cmd == "audit":
        return asyncio.run(_audit(args))
    if args.cmd == "grants":
        return asyncio.run(_grants(args))
    if args.cmd == "tasks":
        return asyncio.run(_prune(args.days))
    return asyncio.run(_pin(args.alias))


if __name__ == "__main__":
    raise SystemExit(main())
