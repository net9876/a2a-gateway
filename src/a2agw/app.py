"""Application factory."""

from __future__ import annotations

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

import anyio
from a2a.server.routes.jsonrpc_dispatcher import JsonRpcDispatcher
from starlette.applications import Starlette

from a2agw.audit.chain import AuditChainWriter, ChainedSink
from a2agw.audit.events import AuditSink, log_sink
from a2agw.config import Settings
from a2agw.dataplane.downstream import Catalog, HttpClientFactory, default_http_client_factory
from a2agw.dataplane.handler import RoutingRequestHandler
from a2agw.dataplane.routes import Gateway, GatewayContextBuilder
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
from a2agw.store.db import make_engine, sessionmaker
from a2agw.tasks.ownership import InMemoryOwnershipStore, OwnershipStore
from a2agw.tasks.sql import SqlOwnershipStore


def build_verifier(
    settings: Settings, registry: Registry, jwks: JwksFetcher | None = None
) -> EntraTokenVerifier:
    if jwks is None:
        if settings.dev_jwks_file:
            jwks = file_jwks_fetcher(settings.dev_jwks_file)
        else:
            url = settings.resolved_jwks_url()
            if not url:
                raise ValueError("no JWKS source: set A2AGW_TENANT_ID or A2AGW_DEV_JWKS_FILE")
            jwks = http_jwks_fetcher(url)
    callers = registry.callers_by_client_id()
    return EntraTokenVerifier(
        jwks=JwksCache(jwks),
        issuer=settings.resolved_issuer(),
        audiences=settings.audiences,
        callers=lambda: callers,
        user_client_ids=settings.user_client_ids,
        user_scope=settings.user_scope,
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
) -> Starlette:
    settings = settings or Settings()
    registry = registry or load_registry(settings.registry_dir)
    engine = make_engine(settings.database_url) if settings.database_url else None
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
    handler = RoutingRequestHandler(ownership=ownership, audit=audit)
    gateway = Gateway(
        catalog=catalog,
        verifier=build_verifier(settings, registry, jwks),
        policy=policy or (OpaPolicy(settings.opa_url) if settings.opa_url else AllowListPolicy()),
        dispatcher=JsonRpcDispatcher(
            request_handler=handler,
            context_builder=GatewayContextBuilder(),
            enable_v0_3_compat=True,  # PROTO-001
        ),
        audit=audit,
    )

    @asynccontextmanager
    async def lifespan(_app: Starlette) -> AsyncIterator[None]:
        await gateway.reload_policy_data()
        async with anyio.create_task_group() as tg:
            if chain is not None:
                tg.start_soon(chain.run, settings.audit_chain_flush_seconds)
            yield
            tg.cancel_scope.cancel()  # the writer flushes what is queued on the way out
        await catalog.aclose()
        await gateway.policy.aclose()
        if engine is not None:
            await engine.dispose()

    app = Starlette(routes=gateway.routes(), lifespan=lifespan)
    app.state.gateway = gateway
    app.state.audit_chain = chain
    return app
