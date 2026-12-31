"""Admin API: look at the registry in force, stop something, lift the stop (MGW-013).

It cannot approve anything; that takes a merged pull request. Role ``Models.Admin``.
"""

from __future__ import annotations

import uuid
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime
from typing import Any

from starlette.requests import Request
from starlette.responses import Response
from starlette.routing import Route

from a2agw.identity.principal import Principal
from a2agw.store.db import transaction
from modelgw.audit import ModelEvent, Sink
from modelgw.contract import parse_json
from modelgw.errors import GatewayError
from modelgw.registry.eligibility import refusals, warnings
from modelgw.service import ModelService
from modelgw.state import SqlState
from modelgw.store import registry as store

ROLE = "Models.Admin"
Handler = Callable[[Request], Awaitable[dict[str, Any]]]


def admin_routes(
    service: ModelService,
    state: SqlState,
    guarded: Callable[[Handler], Callable[[Request], Awaitable[Response]]],
    audit: Sink,
) -> list[Route]:
    async def admin(request: Request, what: str) -> Principal:
        event = ModelEvent(f"admin.{what}", "deny", f"mgw-{uuid.uuid4().hex}")
        try:
            principal = await service.authenticate(request.headers)
            event.of(principal)
            if ROLE not in principal.roles:
                raise GatewayError("forbidden", f"The role {ROLE} is required.")
            event.decision = "allow"
            return principal
        except GatewayError as exc:
            event.reason = exc.reason
            raise
        finally:
            audit(event)

    async def show(request: Request) -> dict[str, Any]:
        await admin(request, "registry")
        registry = state.registry
        if registry is None:
            raise GatewayError("gateway_unavailable", "The registry is not available.")
        today = datetime.now(UTC).date()
        async with state.sessions() as session:
            stopped = [store.suspension_view(s) for s in await store.active(session)]
        return {
            "generation": state.generation,
            "deployments": {
                d.id: {
                    "state": d.state,
                    "model": d.model.id,
                    "price": d.price.id,
                    "price_version": d.price.version,
                    "refused": list(refusals(d, today)),
                }
                for d in registry.deployments.values()
            },
            "profiles": {
                p.id: {"version": p.version, "mode": p.mode, "candidates": list(p.candidates)}
                for p in registry.profiles.values()
            },
            "suspensions": stopped,
            "warnings": warnings(registry, today),
        }

    async def suspend(request: Request) -> dict[str, Any]:
        principal = await admin(request, "suspend")
        raw = await request.body()
        body = parse_json(raw[:10_000])
        fields = [body.get(k) for k in ("kind", "target", "reason")]
        if set(body) != {"kind", "target", "reason"} or not all(isinstance(v, str) for v in fields):
            raise GatewayError("invalid_request", "Send kind, target and reason.")
        kind, target, reason = (str(v) for v in fields)
        try:
            async with transaction(state.sessions) as session:
                row = await store.suspend(
                    session, kind, target, reason=reason[:500], actor=principal.key
                )
                view = store.suspension_view(row)
        except store.NotFound:
            raise GatewayError("not_found", "There is no such entry.") from None
        except store.RegistryStoreError as exc:
            raise GatewayError("invalid_request", str(exc)) from None
        await state.refresh()
        return view

    async def lift(request: Request) -> dict[str, Any]:
        principal = await admin(request, "reinstate")
        try:
            async with transaction(state.sessions) as session:
                row = await store.lift(session, request.path_params["id"], actor=principal.key)
                view = store.suspension_view(row)
        except store.NotFound:
            raise GatewayError("not_found", "There is no such suspension.") from None
        await state.refresh()
        return view

    return [
        Route("/admin/v1/registry", guarded(show)),
        Route("/admin/v1/suspensions", guarded(suspend), methods=["POST"]),
        Route("/admin/v1/suspensions/{id:int}", guarded(lift), methods=["DELETE"]),
    ]
