"""Admin API ``/admin/v1`` (M2e: REG-007). Pattern from MCP Gateway ADR 0005.

Same Entra token validation as the data plane. The caller must be a registered caller (an
agent acting as itself) holding the ``A2a.Admin`` app role; users are refused. The actor
recorded in ``admin_audit`` is ``caller:<name>``; every request, allowed or not, is also in
the gateway audit stream.

Approval stays in Git (owner decision 2026-12-15): this API can only apply what is already
merged into the gateway's ``registry/``, and switch agents or callers off and on again.

    GET    /admin/v1/agents              agents as stored, with effective state
    GET    /admin/v1/agents/{alias}/card verified card, changed card for review, history
    GET    /admin/v1/suspensions         active kill-switch entries
    POST   /admin/v1/suspensions         {"kind": "agent" | "caller", "target", "reason"}
    DELETE /admin/v1/suspensions/{id}    reinstate
    POST   /admin/v1/manifests/apply     {"dry_run": bool}
    GET    /admin/v1/task-grants/{id}    grant tree of a task root: status and what was spent
    POST   /admin/v1/task-grants/{id}/revoke  {"reason"}: a root ID ends the task, a grant ID a branch
    GET    /admin/v1/changes?limit=50    recent admin_audit rows, newest first
"""

from __future__ import annotations

import json
import uuid
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any, cast

from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker
from starlette.requests import Request
from starlette.responses import JSONResponse, Response
from starlette.routing import Route

from a2agw.audit.events import AuditEvent
from a2agw.dataplane.revalidate import CardChecker
from a2agw.dataplane.routes import Gateway
from a2agw.identity.principal import Principal
from a2agw.registry.manifests import ManifestError
from a2agw.store import cards
from a2agw.store import registry as store
from a2agw.store.db import transaction
from a2agw.store.sync import RegistrySync
from a2agw.taskgrants.service import GrantError

ADMIN_ROLE = "A2a.Admin"
MAX_CHANGES = 500

Handler = Callable[[Request, Principal], Awaitable[Response]]


@dataclass(slots=True)
class AdminDeps:
    gateway: Gateway
    sessions: async_sessionmaker[AsyncSession]
    sync: RegistrySync
    registry_dir: Path
    registry_release: int = 0
    checker: CardChecker | None = None


def _error(status: int, code: str, message: str) -> JSONResponse:
    return JSONResponse({"error": code, "message": message}, status_code=status)


async def _body(request: Request) -> dict[str, Any]:
    raw = await request.body()
    if not raw:
        return {}
    try:
        data = json.loads(raw)
    except ValueError:
        raise store.RegistryStoreError("body must be a JSON object") from None
    if not isinstance(data, dict):
        raise store.RegistryStoreError("body must be a JSON object")
    return cast(dict[str, Any], data)


def admin_routes(deps: AdminDeps) -> list[Route]:
    gw = deps.gateway

    def guarded(action: str, handler: Handler) -> Callable[[Request], Awaitable[Response]]:
        async def endpoint(request: Request) -> Response:
            request_id = uuid.uuid4().hex
            principal = await gw.authenticate(request, request_id)
            if isinstance(principal, Response):
                return principal
            is_agent = principal.kind == "agent" and principal.caller is not None
            allowed = is_agent and ADMIN_ROLE in principal.roles
            policy_id = (
                "a2agw.admin_role"
                if allowed
                else ("a2agw.role_required" if is_agent else "a2agw.principal_type")
            )
            gw.audit(
                AuditEvent(
                    event=f"admin.{action}",
                    decision="allow" if allowed else "deny",
                    policy_id=policy_id,
                    request_id=request_id,
                ).with_principal(principal)
            )
            if not allowed:
                msg = (
                    f"the {ADMIN_ROLE} role is required"
                    if is_agent
                    else "the admin API accepts only registered callers acting as themselves"
                )
                return _error(403, "forbidden", msg)
            try:
                return await handler(request, principal)
            except GrantError as exc:
                return _error(exc.status, exc.code, "task grant request refused")
            except store.NotFound as exc:
                return _error(404, "not_found", str(exc))
            except (store.RegistryStoreError, ManifestError) as exc:
                return _error(400, "invalid", str(exc))

        return endpoint

    def actor(p: Principal) -> str:
        return f"caller:{p.caller}"

    async def list_agents(_: Request, __: Principal) -> Response:
        enforced = gw.catalog.registry
        async with deps.sessions() as s:
            rows = await store.agents(s)
            card_states = await cards.states(s)
        return JSONResponse(
            {
                "generation": deps.sync.generation,
                "agents": [
                    {
                        "alias": r.alias,
                        "name": r.manifest.get("name"),
                        "owner": r.manifest.get("owner"),
                        "state": r.state,
                        "suspended": r.alias in enforced.suspended.agents,
                        "card_sha256": r.manifest.get("card_sha256"),
                        "manifest_hash": r.manifest_hash,
                        "revision": r.revision,
                        "updated_at": r.updated_at.isoformat(),
                        "card": card_states.get(r.alias),
                    }
                    for r in rows
                ],
            }
        )

    async def agent_card(request: Request, _: Principal) -> Response:
        alias = request.path_params["alias"]
        async with deps.sessions() as s:
            out = await cards.detail(s, alias)
        if out is None:
            raise store.NotFound(f"no card state for agent '{alias}'")
        return JSONResponse(out)

    async def list_suspensions(_: Request, __: Principal) -> Response:
        async with deps.sessions() as s:
            return JSONResponse([store.suspension_view(r) for r in await store.active(s)])

    async def create_suspension(request: Request, p: Principal) -> Response:
        body = await _body(request)
        async with transaction(deps.sessions) as s:
            row = await store.suspend(
                s,
                str(body.get("kind", "")),
                str(body.get("target", "")),
                reason=str(body.get("reason", "")),
                actor=actor(p),
            )
            out = store.suspension_view(row)
        await deps.sync.refresh()  # this replica at once; the others on their next poll
        return JSONResponse(out, status_code=201)

    async def delete_suspension(request: Request, p: Principal) -> Response:
        async with transaction(deps.sessions) as s:
            row = await store.lift(s, int(request.path_params["id"]), actor=actor(p))
            out = store.suspension_view(row)
        await deps.sync.refresh()
        return JSONResponse(out)

    async def apply(request: Request, p: Principal) -> Response:
        dry_run = bool((await _body(request)).get("dry_run", False))
        async with deps.sessions() as s:
            async with s.begin():
                result = await store.apply_all(
                    s,
                    deps.registry_dir,
                    actor=actor(p),
                    lock=True,
                    release=deps.registry_release,
                )
                if dry_run:
                    await s.rollback()
        if not dry_run and result.changed:
            await deps.sync.refresh()
        if not dry_run and deps.checker is not None:
            await deps.checker.retry_now()  # checks run in the background, not in this request
        out: dict[str, Any] = {"dry_run": dry_run, "changes": result.changes}
        if result.skipped:
            out["skipped"] = result.skipped
        return JSONResponse(out)

    async def show_grants(request: Request, _: Principal) -> Response:
        return JSONResponse(await gw.task_grants.tree(request.path_params["id"]))

    async def revoke_grant(request: Request, p: Principal) -> Response:
        reason = str((await _body(request)).get("reason", ""))
        ended = await gw.task_grants.revoke(
            request.path_params["id"], actor=actor(p), reason=reason
        )
        return JSONResponse({"revoked": ended})

    async def list_changes(request: Request, _: Principal) -> Response:
        raw = request.query_params.get("limit", "50")
        if not raw.isdigit() or not 1 <= int(raw) <= MAX_CHANGES:
            raise store.RegistryStoreError(f"limit must be 1..{MAX_CHANGES}")
        async with deps.sessions() as s:
            return JSONResponse([store.change_view(r) for r in await store.changes(s, int(raw))])

    return [
        Route("/admin/v1/agents", guarded("agents.list", list_agents), methods=["GET"]),
        Route("/admin/v1/agents/{alias}/card", guarded("agents.card", agent_card), methods=["GET"]),
        Route(
            "/admin/v1/suspensions", guarded("suspensions.list", list_suspensions), methods=["GET"]
        ),
        Route(
            "/admin/v1/suspensions",
            guarded("suspensions.create", create_suspension),
            methods=["POST"],
        ),
        Route(
            "/admin/v1/suspensions/{id:int}",
            guarded("suspensions.delete", delete_suspension),
            methods=["DELETE"],
        ),
        Route("/admin/v1/manifests/apply", guarded("manifests.apply", apply), methods=["POST"]),
        Route(
            "/admin/v1/task-grants/{id}", guarded("task_grants.show", show_grants), methods=["GET"]
        ),
        Route(
            "/admin/v1/task-grants/{id}/revoke",
            guarded("task_grants.revoke", revoke_grant),
            methods=["POST"],
        ),
        Route("/admin/v1/changes", guarded("changes.list", list_changes), methods=["GET"]),
    ]
