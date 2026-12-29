"""Application factory."""

from __future__ import annotations

import logging
from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager
from dataclasses import replace

import anyio
from a2a.server.routes.jsonrpc_dispatcher import JsonRpcDispatcher
from a2a.server.routes.rest_dispatcher import RestDispatcher
from starlette.applications import Starlette

from a2agw import telemetry
from a2agw.admin.api import AdminDeps, admin_routes
from a2agw.audit.chain import AuditChainWriter, ChainedSink
from a2agw.audit.events import AuditEvent, AuditSink, log_sink
from a2agw.config import Settings
from a2agw.dataplane.admission import (
    AdmissionStore,
    MemoryAdmissionStore,
    SqlAdmissionStore,
    TrafficLimits,
)
from a2agw.dataplane.delegation import ChainSigner
from a2agw.dataplane.dlp import DlpActions
from a2agw.dataplane.downstream import Catalog, HttpClientFactory, default_http_client_factory
from a2agw.dataplane.handler import RoutingRequestHandler
from a2agw.dataplane.limits import Rate
from a2agw.dataplane.revalidate import CardChecker, MemoryCards, SqlCards
from a2agw.dataplane.routes import Gateway, GatewayContextBuilder
from a2agw.grants.enforce import ENFORCEMENT_POINT, GrantEnforcer
from a2agw.grants.signed import Signer, Trust
from a2agw.identity.on_behalf_of import (
    DelegationSigner,
    EntraOnBehalfOf,
    TokenExchanger,
    UserIdentity,
    managed_identity_assertion,
)
from a2agw.identity.tokens import (
    EntraTokenVerifier,
    JwksCache,
    JwksFetcher,
    file_jwks_fetcher,
    http_jwks_fetcher,
)
from a2agw.policy.allowlist import AllowListPolicy
from a2agw.policy.opa import OpaPolicy
from a2agw.policy.pdp import AccessPolicy
from a2agw.registry.manifests import Registry, load_registry
from a2agw.store.cards import Schedule
from a2agw.store.db import make_engine, sessionmaker, transaction, upgrade
from a2agw.store.registry import Snapshot, apply_all
from a2agw.store.sync import RegistrySync
from a2agw.taskgrants.service import TaskGrants
from a2agw.tasks.ownership import InMemoryOwnershipStore, OwnershipStore
from a2agw.tasks.sql import SqlOwnershipStore

logger = logging.getLogger(__name__)


def build_verifier(
    settings: Settings, registry: Callable[[], Registry], jwks: JwksFetcher | None = None
) -> EntraTokenVerifier:
    """``registry`` returns the registry in force, so caller changes apply without a restart."""
    if jwks is None:
        if settings.dev_jwks_file:
            jwks = file_jwks_fetcher(settings.dev_jwks_file)
        else:
            url = settings.resolved_jwks_url()
            if not url:
                raise ValueError("no JWKS source: set A2AGW_TENANT_ID or A2AGW_DEV_JWKS_FILE")
            jwks = http_jwks_fetcher(url)
    cache: dict[int, dict[str, str]] = {}

    def callers() -> dict[str, str]:
        current = registry()
        key = id(current)
        if key not in cache:
            cache.clear()
            cache[key] = current.callers_by_client_id()
        return cache[key]

    return EntraTokenVerifier(
        jwks=JwksCache(jwks),
        issuer=settings.resolved_issuer(),
        audiences=settings.audiences,
        callers=callers,
        user_client_ids=settings.user_client_ids,
        user_scope=settings.user_scope,
        delegated_callers=lambda: frozenset(
            c.name for c in registry().callers.values() if c.on_behalf_of
        ),
    )


def build_user_identity(
    settings: Settings, registry: Callable[[], Registry], exchanger: TokenExchanger | None = None
) -> UserIdentity:
    if exchanger is None and settings.obo_client_id:
        if not settings.tenant_id:
            raise ValueError("A2AGW_OBO_CLIENT_ID needs A2AGW_TENANT_ID")
        host = "https://login.microsoftonline.com"
        exchanger = EntraOnBehalfOf(
            token_url=f"{host}/{settings.tenant_id}/oauth2/v2.0/token",
            client_id=settings.obo_client_id,
            client_assertion=managed_identity_assertion(settings.azure_client_id),
            audiences=settings.obo_audiences,
        )
    signer = (
        DelegationSigner(
            settings.delegation_key.get_secret_value(),
            key_id=settings.delegation_key_id,
            issuer=settings.delegation_issuer or settings.public_url,
        )
        if settings.delegation_key is not None
        else None
    )
    return UserIdentity(registry, exchanger=exchanger, signer=signer)


def build_enforcer(settings: Settings) -> GrantEnforcer | None:
    if settings.grant_trust_file is None or settings.decision_key_file is None:
        return None
    return GrantEnforcer(
        Trust.from_file(settings.grant_trust_file),
        Signer.from_pem(ENFORCEMENT_POINT, settings.decision_key_file),
    )


def create_app(
    settings: Settings | None = None,
    *,
    registry: Registry | None = None,
    http_factory: HttpClientFactory | None = None,
    jwks: JwksFetcher | None = None,
    audit: AuditSink = log_sink,
    policy: AccessPolicy | None = None,
    ownership: OwnershipStore | None = None,
    token_exchanger: TokenExchanger | None = None,
) -> Starlette:
    settings = settings or Settings()
    engine = (
        make_engine(
            settings.database_url,
            entra_auth=settings.database_entra_auth,
            azure_client_id=settings.azure_client_id,
        )
        if settings.database_url
        else None
    )
    # With a database and no registry handed in, the registry lives in the database
    # (REG-007): applied from registry_dir at start-up, then polled for changes.
    registry_in_db = engine is not None and registry is None
    if registry is None:
        registry = (
            Registry(agents={}, callers={})
            if registry_in_db
            else load_registry(settings.registry_dir)
        )
    chain: AuditChainWriter | None = None
    if engine is not None and settings.audit_chain:  # AUD-002
        chained = ChainedSink(audit, max_pending=settings.audit_chain_max_pending)
        chain = AuditChainWriter(chained, sessionmaker(engine), batch=settings.audit_chain_batch)
        audit = chained
    catalog = Catalog(
        registry,
        public_url=settings.public_url,
        http_factory=http_factory
        or default_http_client_factory(
            settings.request_timeout_seconds, settings.connect_timeout_seconds
        ),
        audit=audit,
        card_ttl_seconds=settings.card_ttl_seconds,
    )
    if ownership is None:
        ownership = SqlOwnershipStore(engine) if engine is not None else InMemoryOwnershipStore()
    user_identity = build_user_identity(settings, lambda: catalog.registry, token_exchanger)
    task_grants = TaskGrants(  # ADR 0016; without a database every task is refused
        sessionmaker(engine) if engine is not None else None,
        user_identity.signer,
        lambda: catalog.registry,
    )
    handler = RoutingRequestHandler(
        ownership=ownership,
        audit=audit,
        request_timeout=settings.request_timeout_seconds,
        stream_idle_timeout=settings.stream_idle_seconds,
        enforcer=build_enforcer(settings),
        dlp_actions=DlpActions(settings.dlp_request_action, settings.dlp_response_action),
        task_grants=task_grants,
    )
    admission: AdmissionStore = (
        SqlAdmissionStore(sessionmaker(engine)) if engine is not None else MemoryAdmissionStore()
    )
    limits = TrafficLimits(
        caller_rate=Rate.parse(settings.caller_rate) if settings.caller_rate else None,
        caller_concurrency=settings.caller_concurrency,
        agent_rate=Rate.parse(settings.agent_rate) if settings.agent_rate else None,
        agent_concurrency=settings.agent_concurrency,
        root_call_budget=settings.root_call_budget,
        root_fanout=settings.root_fanout,
        lease_seconds=settings.admission_lease_seconds,
    )
    signer = ChainSigner(
        [k.get_secret_value() for k in settings.chain_keys],
        ttl_seconds=settings.chain_ttl_seconds,
    )
    context_builder = GatewayContextBuilder(signer)
    gateway = Gateway(
        catalog=catalog,
        verifier=build_verifier(settings, lambda: catalog.registry, jwks),
        policy=policy or (OpaPolicy(settings.opa_url) if settings.opa_url else AllowListPolicy()),
        dispatcher=JsonRpcDispatcher(
            request_handler=handler,
            context_builder=context_builder,
            enable_v0_3_compat=True,  # PROTO-001
        ),
        rest=RestDispatcher(handler, context_builder),  # PROTO-006
        audit=audit,
        signer=signer,
        user_identity=user_identity,
        task_grants=task_grants,
        admission=admission,
        limits=limits,
        max_request_bytes=settings.max_request_bytes,
        max_delegation_depth=settings.max_delegation_depth,
    )

    schedule = Schedule(
        revalidate_seconds=settings.card_revalidate_seconds,
        retry_min_seconds=settings.card_retry_min_seconds,
        retry_max_seconds=settings.card_retry_max_seconds,
    )
    sync: RegistrySync | None = None
    checker: CardChecker  # REG-009
    routes = gateway.routes()
    if registry_in_db:
        assert engine is not None
        sessions = sessionmaker(engine)

        async def on_change(snapshot: Snapshot) -> None:
            await gateway.replace_registry(snapshot.registry)
            audit(
                AuditEvent(
                    event="registry.reloaded",
                    decision="allow",
                    reason=f"generation {snapshot.generation}",
                )
            )

        sync = RegistrySync(sessions, on_change)
        checker = CardChecker(
            SqlCards(sessions, schedule),
            catalog.open_client,
            audit,
            sync.refresh,
            timeout=settings.card_check_timeout_seconds,
            concurrency=settings.card_check_concurrency,
        )
        routes += admin_routes(
            AdminDeps(
                gateway=gateway,
                sessions=sessions,
                sync=sync,
                registry_dir=settings.registry_dir,
                registry_release=settings.registry_release,
                checker=checker,
            )
        )
    else:
        memory = MemoryCards(registry, schedule)

        async def on_card_change() -> None:
            current = catalog.registry
            catalog.replace_registry(replace(current, cards=dict(memory.cards)))

        checker = CardChecker(
            memory,
            catalog.open_client,
            audit,
            on_card_change,
            timeout=settings.card_check_timeout_seconds,
            concurrency=settings.card_check_concurrency,
        )
    if settings.card_check_enabled:  # otherwise nothing here would lift the block again
        catalog.on_rejected = checker.report

    @asynccontextmanager
    async def lifespan(_app: Starlette) -> AsyncIterator[None]:
        telemetry.configure()  # OBS-001: only when OTEL_EXPORTER_OTLP_* is set
        if engine is not None and settings.database_migrate_on_start:
            await upgrade(engine)
        if sync is not None and engine is not None:
            if settings.registry_apply_on_start:
                async with transaction(sessionmaker(engine)) as session:
                    applied = await apply_all(
                        session,
                        settings.registry_dir,
                        actor="system:startup",
                        lock=True,
                        release=settings.registry_release,
                    )
                if applied.skipped:
                    logger.warning("registry not applied at start-up: %s", applied.skipped)
            await sync.refresh(force=True)
        else:
            await gateway.reload_policy_data()
        async with anyio.create_task_group() as tg:
            if chain is not None:
                tg.start_soon(chain.run, settings.audit_chain_flush_seconds)
            if sync is not None:
                tg.start_soon(sync.run, settings.registry_refresh_seconds)
            if settings.card_check_enabled:
                tg.start_soon(checker.run, settings.card_check_poll_seconds)
            yield
            tg.cancel_scope.cancel()  # the writer flushes what is queued on the way out
        await catalog.aclose()
        await gateway.policy.aclose()
        if engine is not None:
            await engine.dispose()

    app = Starlette(routes=routes, lifespan=lifespan)
    app.state.gateway = gateway
    app.state.registry_sync = sync
    app.state.audit_chain = chain
    app.state.card_checker = checker
    return app
