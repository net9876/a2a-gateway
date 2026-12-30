"""Application factory and HTTP surface."""

from __future__ import annotations

import logging
from collections.abc import AsyncGenerator, Awaitable, Callable, Mapping
from contextlib import asynccontextmanager
from typing import Any, cast

import anyio
import httpx
from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import JSONResponse, Response
from starlette.routing import Route

from a2agw.identity.tokens import (
    EntraTokenVerifier,
    JwksCache,
    JwksFetcher,
    file_jwks_fetcher,
    http_jwks_fetcher,
)
from a2agw.store.db import transaction
from modelgw.admin import admin_routes
from modelgw.audit import Sink, log_sink
from modelgw.config import Settings
from modelgw.errors import GatewayError
from modelgw.providers.azure_openai import AzureOpenAI, entra_token
from modelgw.providers.base import Adapter
from modelgw.registry.manifests import ModelRegistry, load_registry
from modelgw.service import ModelService
from modelgw.state import MemoryState, SqlState, State
from modelgw.store import db
from modelgw.store import registry as store

log = logging.getLogger(__name__)


def error_response(exc: GatewayError) -> JSONResponse:
    # The OpenAI client repeats some errors by itself. A second call would be paid again.
    headers = {"x-should-retry": "false"}
    if exc.retry_after is not None:
        headers["Retry-After"] = str(exc.retry_after)
    if exc.status == 401:
        headers["WWW-Authenticate"] = "Bearer"
    return JSONResponse(exc.body(), status_code=exc.status, headers=headers)


async def read_body(request: Request, limit: int) -> bytes:
    chunks: list[bytes] = []
    size = 0
    async for chunk in request.stream():
        size += len(chunk)
        if size > limit:
            raise GatewayError("request_too_large", "The request is too large.", limit_bytes=limit)
        chunks.append(chunk)
    return b"".join(chunks)


def build_verifier(
    settings: Settings, registry: Callable[[], ModelRegistry | None], jwks: JwksFetcher | None
) -> EntraTokenVerifier:
    if jwks is None:
        url = settings.resolved_jwks_url()
        if settings.dev_jwks_file:
            jwks = file_jwks_fetcher(settings.dev_jwks_file)
        elif url:
            jwks = http_jwks_fetcher(url)
        else:
            raise ValueError("no signing keys: set MODELGW_TENANT_ID or MODELGW_DEV_JWKS_FILE")

    def callers() -> dict[str, str]:
        current = registry()
        if current is None:
            return {}
        known = [c for c in current.callers.values() if ("caller", c.id) not in current.suspended]
        return {cid: c.id for c in known if (cid := c.client_id())}

    def delegated() -> frozenset[str]:
        current = registry()
        found = current.callers.values() if current else ()
        return frozenset(c.id for c in found if c.on_behalf_of)

    return EntraTokenVerifier(
        jwks=JwksCache(jwks),
        issuer=settings.resolved_issuer(),
        audiences=settings.audiences,
        callers=callers,
        user_client_ids=settings.admin_client_ids,
        user_scope=settings.user_scope,
        delegated_callers=delegated,
    )


def create_app(
    settings: Settings | None = None,
    *,
    jwks: JwksFetcher | None = None,
    adapters: Mapping[str, Adapter] | None = None,
    audit: Sink = log_sink,
) -> Starlette:
    settings = settings or Settings()
    engine = db.engine_for(settings) if settings.database_url else None
    sql = (
        SqlState(
            engine,
            allow_fixtures=settings.allow_fixtures,
            retention_days=settings.dispatch_retention_days,
        )
        if engine is not None
        else None
    )
    state: State = sql or MemoryState(
        load_registry(settings.registry_dir, allow_fixtures=settings.allow_fixtures)
    )
    client: httpx.AsyncClient | None = None
    if adapters is None:
        # The deadline of a request bounds the whole call; redirects are never followed.
        client = httpx.AsyncClient(timeout=httpx.Timeout(None, connect=5.0), trust_env=False)
        token = entra_token(settings.azure_scope, settings.azure_client_id)
        adapters = {"azure-openai": AzureOpenAI(client, token)}
    service = ModelService(
        state=state,
        verifier=build_verifier(settings, lambda: state.registry, jwks),
        adapters=adapters,
        endpoints=settings.endpoints,
        audit=audit,
    )

    def guarded(
        handle: Callable[[Request], Awaitable[dict[str, Any]]],
    ) -> Callable[[Request], Awaitable[Response]]:
        async def endpoint(request: Request) -> Response:
            try:
                return JSONResponse(await handle(request))
            except GatewayError as exc:
                return error_response(exc)

        return endpoint

    async def chat(request: Request) -> dict[str, Any]:
        async def read() -> bytes:
            return await read_body(request, settings.max_request_bytes)

        return await service.chat(request.headers, read)

    async def models(request: Request) -> dict[str, Any]:
        return await service.profiles(request.headers)

    async def healthz(_: Request) -> Response:
        return JSONResponse({"status": "ok"})

    async def readyz(_: Request) -> Response:
        ready = state.registry is not None
        return JSONResponse({"ready": ready}, status_code=200 if ready else 503)

    @asynccontextmanager
    async def lifespan(_: Starlette) -> AsyncGenerator[None]:
        if sql is not None and engine is not None:
            if settings.database_migrate_on_start:
                await db.upgrade(engine)
            if settings.registry_apply_on_start:
                async with transaction(sql.sessions) as session:
                    applied = await store.apply_all(
                        session,
                        settings.registry_dir,
                        actor="system:startup",
                        release=settings.registry_release,
                        allow_fixtures=settings.allow_fixtures,
                    )
                if applied.skipped:
                    log.warning("registry not applied at start-up: %s", applied.skipped)
            await sql.refresh()
        async with anyio.create_task_group() as tasks:
            if sql is not None:
                tasks.start_soon(sql.run, settings.registry_refresh_seconds)
            yield
            tasks.cancel_scope.cancel()
        if client is not None:
            await client.aclose()
        if engine is not None:
            await engine.dispose()

    routes = [
        Route("/healthz", healthz),
        Route("/readyz", readyz),
        Route("/v1/chat/completions", guarded(chat), methods=["POST"]),
        Route("/v1/models", guarded(models)),
    ]
    if sql is not None:
        routes += admin_routes(service, sql, guarded, audit)
    app = Starlette(routes=routes, lifespan=lifespan)
    app.state.service = cast(Any, service)
    return app
