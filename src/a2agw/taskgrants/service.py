"""The grant tree: who may do what for one authorized task (ADR 0016).

- :meth:`TaskGrants.start` records an authenticated request and makes the root grant.
- :meth:`TaskGrants.present` checks a grant a caller sends: signed here, held by this caller, for
  this user, not expired, not revoked, and made under the policy in force.
- :meth:`TaskGrants.issue` makes the two grants of one hop: ``a2a`` to pass the task on through
  this gateway, ``mcp`` for the tools of this one agent. They are always derived from the parent
  in the database, never from what the caller says.
- :meth:`TaskGrants.tool_call` is asked by the MCP gateway before every tool call.

Grants are never cached. Everything that spends the budget or changes the tree first locks the
root's row, so branches, retries and replicas are counted one after the other, and nothing is
issued under a grant that is being revoked. A database that does not answer refuses the call.
"""

from __future__ import annotations

import hashlib
import json
import re
import time
import uuid
from collections.abc import AsyncIterator, Callable, Collection
from contextlib import asynccontextmanager
from dataclasses import dataclass
from typing import Any

import anyio
from sqlalchemy import delete, func, select, update
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from a2agw.identity.on_behalf_of import ASSERTION_JWT_TYPE, DelegationSigner
from a2agw.identity.on_behalf_of import HEADER as DELEGATION_HEADER
from a2agw.identity.principal import Principal
from a2agw.registry.manifests import AgentManifest, Registry
from a2agw.store import models as m
from a2agw.store.changes import audit_change
from a2agw.taskgrants.policy import TaskPolicy

HEADER = "A2A-Gateway-Grant"
"""From the gateway to the agent, and back from the agent with its own calls."""
PERMISSIONS_HEADER = "A2A-Gateway-Permissions"
"""Optional, from a caller: hand on only these permissions (space separated)."""
GRANT_JWT_TYPE = "a2a-grant+jwt"
MAX_USES = 3
"""How often one message or tool call may be sent with the same key, the first time included."""
DB_SECONDS = 10.0
_KEY = re.compile(r"^[A-Za-z0-9_-]{8,64}$")


class GrantError(Exception):
    """``code`` is safe for the caller and the audit. ``status`` 404 looks like an unknown agent."""

    def __init__(self, code: str, status: int = 403, **detail: Any) -> None:
        super().__init__(code)
        self.code = code
        self.status = status
        self.detail = detail


@dataclass(frozen=True, slots=True)
class Held:
    """A grant that was presented and is valid now."""

    grant_id: str
    root_id: str
    holder: str
    origin: str
    path: tuple[str, ...]
    permissions: frozenset[str]
    expires_at: float
    tenant_id: str
    user_id: str
    resource_type: str
    resource_id: str
    policy: TaskPolicy

    def audit(self) -> dict[str, Any]:
        return {
            "task": self.policy.task,
            "policy_version": self.policy.version,
            "resource": f"{self.resource_type}/{self.resource_id}",
            "grant": self.grant_id,
        }


@dataclass(frozen=True, slots=True)
class Issued:
    headers: dict[str, str]
    a2a_id: str
    mcp_id: str


def _sha256(value: Any) -> str:
    text = json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    return hashlib.sha256(text.encode()).hexdigest()


def _text(body: dict[str, Any], key: str, maximum: int) -> str:
    value = body.get(key)
    if not isinstance(value, str) or not value.strip() or len(value) > maximum:
        raise GrantError("invalid_request", 400, field=key)
    return value


class TaskGrants:
    def __init__(
        self,
        sessions: async_sessionmaker[AsyncSession] | None,
        signer: DelegationSigner | None,
        registry: Callable[[], Registry],
        *,
        clock: Callable[[], float] = time.time,
    ) -> None:
        self._sessions = sessions
        self._signer = signer
        self._registry = registry
        self._clock = clock

    # ---- plumbing ------------------------------------------------------------------------

    @asynccontextmanager
    async def _db(self) -> AsyncIterator[AsyncSession]:
        if self._sessions is None:
            raise GrantError("grants_unavailable", 503, reason="not_configured")
        try:
            with anyio.fail_after(DB_SECONDS):
                async with self._sessions.begin() as session:
                    yield session
        except (SQLAlchemyError, OSError, TimeoutError) as exc:
            raise GrantError("grants_unavailable", 503, reason=type(exc).__name__) from None

    @staticmethod
    async def _lock(session: AsyncSession, root_id: str) -> m.TaskRoot:
        """An UPDATE, so that SQLite takes its write lock here too."""
        await session.execute(
            update(m.TaskRoot)
            .where(m.TaskRoot.id == root_id)
            .values(revision=m.TaskRoot.revision + 1)
        )
        root = await session.get(m.TaskRoot, root_id, populate_existing=True)
        if root is None:
            raise GrantError("grant_invalid", reason="unknown")
        return root

    def _policy(self, root: m.TaskRoot) -> TaskPolicy:
        """The policy in force, if it is still the one the task was authorized under."""
        policy = self._registry().tasks.get(root.task)
        if policy is None or policy.digest != root.policy_hash:
            raise GrantError("policy_changed")
        return policy

    def _alive(self, root: m.TaskRoot, grant: m.TaskGrant) -> TaskPolicy:
        now = self._clock()
        if grant.status != "active":
            raise GrantError("grant_revoked")
        if grant.expires_at <= now or root.expires_at <= now:
            raise GrantError("grant_expired")
        off = self._registry().suspended
        if off.agents & set(grant.path) or root.origin in off.callers:
            raise GrantError("grant_suspended")
        return self._policy(root)

    # ---- root ----------------------------------------------------------------------------

    async def start(self, principal: Principal, body: dict[str, Any]) -> dict[str, Any]:
        """``{task, resource: {type, id}, message, request_id}``. ``task`` and ``resource`` may be
        a model's proposal: they count only if this user's own words, checked here, name exactly
        that resource, and the policy lets this user and application start that task."""
        tenant, user, origin = principal.tenant_id, principal.user_id, principal.caller
        registry = self._registry()
        caller = registry.callers.get(origin) if origin else None
        if (
            principal.kind != "agent_for_user"
            or not tenant
            or not user
            or origin is None
            or caller is None
            or caller.agent is not None
            or origin in registry.suspended.callers
        ):
            raise GrantError("task_not_allowed", reason="initiator")
        name = _text(body, "task", 64)
        policy = registry.tasks.get(name)
        if policy is None or origin not in policy.initiators:
            raise GrantError("task_not_allowed", reason="task")
        granted = policy.for_user(principal.roles)
        entry = {
            t: granted & policy.edge(origin, t)
            for t in policy.targets(origin)
            if registry.agents[t].state == "approved"
        }
        permissions = frozenset[str]().union(*entry.values()) if entry else frozenset[str]()
        if not permissions:
            raise GrantError("task_not_allowed", reason="user")
        if policy.approval != "none":
            raise GrantError("approval_required", task=name)
        request_key = _text(body, "request_id", 64)
        if not _KEY.match(request_key):
            raise GrantError("invalid_request", 400, field="request_id")
        message = _text(body, "message", 8000)
        raw: Any = body.get("resource")
        if not isinstance(raw, dict):
            raise GrantError("invalid_request", 400, field="resource")
        resource: dict[str, Any] = raw  # pyright: ignore[reportUnknownVariableType]
        resource_id = _text(resource, "id", 200)
        if resource.get("type") != policy.resource_type:
            raise GrantError("invalid_request", 400, field="resource")
        named = policy.mentioned(message)
        if policy.conflicts(message):
            raise GrantError("clarification_required", 409, reason="intent_unclear")
        if len(named) != 1:
            reason = "resource_ambiguous" if named else "resource_missing"
            raise GrantError("clarification_required", 409, reason=reason, candidates=named[:10])
        if named[0] != resource_id:
            raise GrantError("clarification_required", 409, reason="resource_mismatch")

        if self._signer is None:
            raise GrantError("grants_unavailable", 503, reason="not_configured")
        now = self._clock()
        digest = _sha256([request_key, name, policy.resource_type, resource_id, message])
        async with self._db() as session:
            same = select(m.TaskRoot).where(
                m.TaskRoot.tenant_id == tenant,
                m.TaskRoot.user_id == user,
                m.TaskRoot.origin == origin,
                m.TaskRoot.request_key == request_key,
            )
            values = {
                "id": uuid.uuid4().hex,
                "tenant_id": tenant,
                "user_id": user,
                "origin": origin,
                "request_key": request_key,
                "request_hash": digest,
                "task": name,
                "policy_version": policy.version,
                "policy_hash": policy.digest,
                "resource_type": policy.resource_type,
                "resource_id": resource_id,
                "agent_calls": 0,
                "tool_calls": 0,
                "revision": 0,
                "created_at": m.utcnow(),
                "expires_at": now + policy.budget.seconds,
            }
            if session.get_bind().dialect.name == "postgresql":
                from sqlalchemy.dialects.postgresql import insert
            else:
                from sqlalchemy.dialects.sqlite import insert
            created = await session.execute(
                insert(m.TaskRoot)
                .values(**values)
                .on_conflict_do_nothing(
                    index_elements=["tenant_id", "user_id", "origin", "request_key"]
                )
                .returning(m.TaskRoot.id)
            )
            is_new = created.scalar_one_or_none() is not None
            root = (await session.scalars(same)).one()
            if is_new:
                grant = m.TaskGrant(
                    id=uuid.uuid4().hex,
                    root_id=root.id,
                    kind="root",
                    holder=origin,
                    path=[],
                    permissions=sorted(permissions),
                    tools=[],
                    expires_at=root.expires_at,
                )
                session.add(grant)
            else:  # the same request again: the same grant, never a second budget
                if root.request_hash != digest:
                    raise GrantError("request_reused", 409)
                grant = (
                    await session.scalars(
                        select(m.TaskGrant).where(
                            m.TaskGrant.root_id == root.id, m.TaskGrant.kind == "root"
                        )
                    )
                ).one()
                self._alive(root, grant)
            token = self._a2a_token(root, grant, now)
            return {
                "root_id": root.id,
                "grant_id": grant.id,
                "grant": token,
                "task": name,
                "policy_version": policy.version,
                "resource": {"type": root.resource_type, "id": root.resource_id},
                "permissions": sorted(grant.permissions),
                "agents": sorted(t for t, p in entry.items() if p),
                "expires_at": int(root.expires_at),
            }

    # ---- a hop ---------------------------------------------------------------------------

    async def present(self, principal: Principal, value: str | None) -> Held:
        """The grant ``principal`` sends with a request."""
        if not value:
            raise GrantError("grant_required")
        if self._signer is None:
            raise GrantError("grants_unavailable", 503, reason="not_configured")
        claims = self._signer.verify(value, typ=GRANT_JWT_TYPE, audience=self._signer.issuer)
        if claims is None:
            raise GrantError("grant_invalid", reason="token")
        caller = self._registry().callers.get(principal.caller) if principal.caller else None
        if caller is None or principal.user_id is None or not caller.on_behalf_of:
            raise GrantError("grant_not_held", reason="caller")
        async with self._db() as session:
            grant = await session.get(m.TaskGrant, str(claims["jti"]))
            root = await session.get(m.TaskRoot, grant.root_id) if grant is not None else None
            if grant is None or root is None or grant.kind == "mcp":
                raise GrantError("grant_invalid", reason="unknown")
            if grant.holder != (caller.agent or caller.name):
                raise GrantError("grant_not_held", reason="holder")
            if (grant.kind == "root") != (caller.agent is None):
                raise GrantError("grant_not_held", reason="kind")
            if (principal.tenant_id, principal.user_id) != (root.tenant_id, root.user_id):
                raise GrantError("grant_not_held", reason="user")
            policy = self._alive(root, grant)
            return self._held(root, grant, policy)

    @staticmethod
    def _held(root: m.TaskRoot, grant: m.TaskGrant, policy: TaskPolicy) -> Held:
        return Held(
            grant_id=grant.id,
            root_id=root.id,
            holder=grant.holder,
            origin=root.origin,
            path=tuple(grant.path),
            permissions=frozenset(grant.permissions),
            expires_at=min(grant.expires_at, root.expires_at),
            tenant_id=root.tenant_id,
            user_id=root.user_id,
            resource_type=root.resource_type,
            resource_id=root.resource_id,
            policy=policy,
        )

    def startable(self, principal: Principal, target: str) -> list[TaskPolicy]:
        """Tasks this user could start through this application that lead to ``target``."""
        registry = self._registry()
        caller = registry.callers.get(principal.caller) if principal.caller else None
        if principal.kind != "agent_for_user" or caller is None or caller.agent is not None:
            return []
        return [
            p
            for _, p in sorted(registry.tasks.items())
            if caller.name in p.initiators
            and p.approval == "none"
            and p.for_user(principal.roles) & p.edge(caller.name, target)
        ]

    @staticmethod
    def reach(held: Held, principal: Principal, target: str) -> frozenset[str]:
        """What ``target`` could get at most: inherited, allowed on this edge by the policy in
        force, and still open to this user. Empty: the target does not exist for this caller."""
        if target in held.path:
            return frozenset()
        return (
            held.permissions
            & held.policy.edge(held.holder, target)
            & held.policy.for_user(principal.roles)
        )

    async def issue(
        self,
        held: Held,
        principal: Principal,
        target: AgentManifest,
        *,
        message_id: str,
        message: Any,
        requested: Collection[str] | None = None,
    ) -> Issued:
        """Headers for one message to ``target``: its ``a2a`` and its ``mcp`` grant. The message ID
        makes a repeated message the same hop: no new grant and nothing spent."""
        permissions = self.reach(held, principal, target.alias)
        if not permissions:
            raise GrantError("path_not_allowed", 404)
        if requested is not None:
            if not requested or set(requested) - permissions:
                raise GrantError("permission_not_held")
            permissions = frozenset(requested)
        rule = target.delegation
        actor = rule.actor() if rule is not None else None
        if self._signer is None or rule is None or actor is None:
            raise GrantError("grants_unavailable", 503, reason="not_configured")
        if not message_id:
            raise GrantError("invalid_request", 400, field="messageId")
        key = hashlib.sha256(message_id.encode()).hexdigest()
        digest = _sha256([message, sorted(permissions)])
        now = self._clock()
        async with self._db() as session:
            root = await self._lock(session, held.root_id)
            parent = await session.get(m.TaskGrant, held.grant_id)
            if parent is None:
                raise GrantError("grant_invalid", reason="unknown")
            policy = self._alive(root, parent)
            rows = await session.scalars(
                select(m.TaskGrant).where(
                    m.TaskGrant.parent_id == parent.id,
                    m.TaskGrant.holder == target.alias,
                    m.TaskGrant.message_key == key,
                )
            )
            existing = {g.kind: g for g in rows}
            if existing:
                a2a, mcp = existing["a2a"], existing["mcp"]
                self._alive(root, a2a)
                if a2a.message_hash != digest:
                    raise GrantError("message_reused", 409)
                if a2a.uses >= MAX_USES:
                    raise GrantError("retries_exhausted", 429)
                a2a.uses += 1
            else:
                budget, path = policy.budget, [*parent.path, target.alias]
                if len(path) > budget.depth:
                    raise GrantError("depth_exceeded")
                if root.agent_calls >= budget.agent_calls:
                    raise GrantError("budget_exhausted", 429, budget="agent_calls")
                children = await session.scalar(
                    select(func.count()).where(
                        m.TaskGrant.parent_id == parent.id, m.TaskGrant.kind == "a2a"
                    )
                )
                if (children or 0) >= budget.fanout:
                    raise GrantError("budget_exhausted", 429, budget="fanout")
                root.agent_calls += 1
                tools = [
                    t.limit(root.resource_id)
                    for t in policy.tools_for(target.alias, permissions)
                    if t.tool in rule.tools
                ]

                def node(kind: str, limits: list[dict[str, Any]]) -> m.TaskGrant:
                    return m.TaskGrant(
                        id=uuid.uuid4().hex,
                        root_id=root.id,
                        parent_id=parent.id,
                        kind=kind,
                        holder=target.alias,
                        path=path,
                        permissions=sorted(permissions),
                        tools=limits,
                        message_key=key,
                        message_hash=digest,
                        uses=1,
                        status="active",
                        created_at=m.utcnow(),
                        expires_at=parent.expires_at,
                    )

                a2a, mcp = node("a2a", []), node("mcp", tools)
                session.add_all([a2a, mcp])
            expires = int(min(a2a.expires_at, root.expires_at, principal.expires_at or 0.0))
            if expires <= now:
                raise GrantError("grant_expired")
            headers = {
                HEADER: self._a2a_token(root, a2a, now, expires),
                DELEGATION_HEADER: self._signer.sign(
                    {
                        **self._claims(root, mcp, now, expires),
                        "aud": rule.audience,
                        # What single-hop assertions carry too (ADR 0015).
                        "actor": actor,
                        "chain": root.id,
                        "tools": sorted(t["tool"] for t in mcp.tools),
                        # Only here: the MCP gateway enforces these and asks back (ADR 0016).
                        "grant": mcp.id,
                        "limits": mcp.tools,
                    }
                ),
            }
            return Issued(headers, a2a.id, mcp.id)

    def _claims(
        self, root: m.TaskRoot, grant: m.TaskGrant, now: float, expires: float
    ) -> dict[str, Any]:
        return {
            "jti": grant.id,
            "iat": int(now),
            "exp": int(expires),
            "tid": root.tenant_id,
            "sub": root.user_id,
            "origin": root.origin,
            "root": root.id,
            "parent": grant.parent_id,
            "holder": grant.holder,
            "path": list(grant.path),
            "task": root.task,
            "policy_version": root.policy_version,
            "resource": {"type": root.resource_type, "id": root.resource_id},
        }

    def _a2a_token(
        self, root: m.TaskRoot, grant: m.TaskGrant, now: float, expires: float | None = None
    ) -> str:
        assert self._signer is not None
        return self._signer.sign(
            {
                **self._claims(root, grant, now, expires or grant.expires_at),
                "aud": self._signer.issuer,
                "permissions": list(grant.permissions),
            },
            typ=GRANT_JWT_TYPE,
        )

    # ---- follow-ups ----------------------------------------------------------------------

    async def bind_task(self, held: Held, alias: str, task_id: str) -> None:
        async with self._db() as session:
            row = await session.get(m.TaskGrantTask, task_id)
            if row is None:
                session.add(m.TaskGrantTask(task_id=task_id, alias=alias, grant_id=held.grant_id))
            elif (row.alias, row.grant_id) != (alias, held.grant_id):
                raise GrantError("task_not_bound", 404)

    async def owns_task(self, held: Held, alias: str, task_id: str) -> bool:
        """Only the very grant that opened a task may follow up on it: another task of the same
        user, through the same agents, cannot."""
        async with self._db() as session:
            row = await session.get(m.TaskGrantTask, task_id)
            return row is not None and (row.alias, row.grant_id) == (alias, held.grant_id)

    # ---- tools ---------------------------------------------------------------------------

    async def tool_call(self, body: dict[str, Any]) -> dict[str, Any]:
        """For the MCP gateway: may this call run now? ``{grant}`` only asks for the status (tool
        listing); with ``{tool, arguments_sha256, call_id}`` the call is counted. The MCP gateway
        has checked the user, the agent and the arguments; this checks what only the tree knows.
        Returns the audit view of the grant."""
        value = _text(body, "grant", 16_000)
        if self._signer is None:
            raise GrantError("grants_unavailable", 503, reason="not_configured")
        registry = self._registry()
        claims = None
        for audience in sorted(
            {a.delegation.audience for a in registry.agents.values() if a.delegation}
        ):
            claims = claims or self._signer.verify(value, typ=ASSERTION_JWT_TYPE, audience=audience)
        if claims is None or claims.get("grant") != claims["jti"]:
            raise GrantError("grant_invalid", reason="token")
        tool = _text(body, "tool", 200) if "tool" in body else None
        async with self._db() as session:
            root_id = str(claims.get("root"))
            root = (
                await session.get(m.TaskRoot, root_id)
                if tool is None
                else await self._lock(session, root_id)
            )
            row = await session.get(m.TaskGrant, str(claims["jti"]))
            if root is None or row is None or row.kind != "mcp" or row.root_id != root.id:
                raise GrantError("grant_invalid", reason="unknown")
            policy = self._alive(root, row)
            view = {
                "root_id": root.id,
                "holder": row.holder,
                "user_id": root.user_id,
                "tenant_id": root.tenant_id,
                "origin": root.origin,
                "depth": len(row.path),
                **self._held(root, row, policy).audit(),
            }
            if tool is None:
                return view
            await self._spend(session, registry, policy, root, row, tool, body)
            return view

    async def status(self, body: dict[str, Any]) -> dict[str, Any]:
        """For the Model Gateway: is this grant valid now, and whose is it? Takes both kinds of
        value an agent holds. Counts nothing and allows nothing by itself (ADR 0018)."""
        value = _text(body, "grant", 16_000)
        if self._signer is None:
            raise GrantError("grants_unavailable", 503, reason="not_configured")
        claims = self._signer.verify(value, typ=GRANT_JWT_TYPE, audience=self._signer.issuer)
        if claims is None:
            return await self.tool_call({"grant": value})
        async with self._db() as session:
            row = await session.get(m.TaskGrant, str(claims["jti"]))
            root = await session.get(m.TaskRoot, row.root_id) if row is not None else None
            if row is None or root is None or row.kind == "mcp":
                raise GrantError("grant_invalid", reason="unknown")
            policy = self._alive(root, row)
            return {
                "root_id": root.id,
                "holder": row.holder,
                "user_id": root.user_id,
                "tenant_id": root.tenant_id,
                "origin": root.origin,
                "depth": len(row.path),
                **self._held(root, row, policy).audit(),
            }

    @staticmethod
    async def _spend(
        session: AsyncSession,
        registry: Registry,
        policy: TaskPolicy,
        root: m.TaskRoot,
        grant: m.TaskGrant,
        tool: str,
        body: dict[str, Any],
    ) -> None:
        agent = registry.agents.get(grant.holder)
        limit = next((t for t in grant.tools if t["tool"] == tool), None)
        if (
            limit is None
            or agent is None
            or agent.state != "approved"
            or agent.delegation is None
            or tool not in agent.delegation.tools
        ):
            raise GrantError("tool_not_granted")
        call, arguments = _text(body, "call_id", 200), _text(body, "arguments_sha256", 64)
        key = hashlib.sha256(call.encode()).hexdigest()
        known = await session.get(m.TaskGrantCall, (grant.id, key))
        if known is not None:
            if (known.tool, known.arguments_hash) != (tool, arguments):
                raise GrantError("call_reused", 409)
            if known.uses >= MAX_USES:
                raise GrantError("retries_exhausted", 429)
            known.uses += 1
            return
        # Per agent and tool over the whole task: asking the agent twice does not double it.
        spent = await session.scalar(
            select(func.count())
            .select_from(m.TaskGrantCall)
            .join(m.TaskGrant, m.TaskGrant.id == m.TaskGrantCall.grant_id)
            .where(
                m.TaskGrant.root_id == root.id,
                m.TaskGrant.holder == grant.holder,
                m.TaskGrantCall.tool == tool,
            )
        )
        if (spent or 0) >= limit["max_calls"]:
            raise GrantError("budget_exhausted", 429, budget="max_calls")
        if root.tool_calls >= policy.budget.tool_calls:
            raise GrantError("budget_exhausted", 429, budget="tool_calls")
        root.tool_calls += 1
        session.add(
            m.TaskGrantCall(
                grant_id=grant.id, call_key=key, tool=tool, arguments_hash=arguments, uses=1
            )
        )

    # ---- revocation and review -----------------------------------------------------------

    async def revoke(
        self, grant_id: str, *, actor: str, reason: str, owner: Principal | None = None
    ) -> list[str]:
        """Ends a grant and everything below it, in one transaction. A root ID ends the whole
        task. With ``owner`` only that user's own task, through the same application."""
        if not reason.strip():
            raise GrantError("invalid_request", 400, field="reason")
        async with self._db() as session:
            named = await session.get(m.TaskGrant, grant_id)
            root_id = named.root_id if named is not None else grant_id
            exists = await session.get(m.TaskRoot, root_id)
            mine = owner is None or (
                exists is not None
                and (exists.tenant_id, exists.user_id, exists.origin)
                == (owner.tenant_id, owner.user_id, owner.caller)
            )
            if exists is None or not mine:
                raise GrantError("not_found", 404)
            root = await self._lock(session, root_id)
            rows = list(
                await session.scalars(
                    select(m.TaskGrant)
                    .where(m.TaskGrant.root_id == root.id)
                    .execution_options(populate_existing=True)
                )
            )
            branch = {named.id} if named is not None else {r.id for r in rows}
            grew = True
            while grew:
                more = {r.id for r in rows if r.parent_id in branch} - branch
                branch |= more
                grew = bool(more)
            ended = [r for r in rows if r.id in branch and r.status == "active"]
            for row in ended:
                row.status, row.revoked_at = "revoked", m.utcnow()
                row.revoked_by, row.revoked_reason = actor, reason.strip()[:500]
            if ended:
                audit_change(
                    session,
                    actor,
                    "grant.revoke",
                    grant_id,
                    {"active": sorted(r.id for r in ended)},
                    {"reason": reason.strip()[:500], "root_id": root.id, "task": root.task},
                )
            return sorted(r.id for r in ended)

    async def tree(self, root_id: str) -> dict[str, Any]:
        """For review: the whole tree with its status and what was spent. No tokens."""
        async with self._db() as session:
            root = await session.get(m.TaskRoot, root_id)
            if root is None:
                raise GrantError("not_found", 404)
            rows = await session.scalars(
                select(m.TaskGrant)
                .where(m.TaskGrant.root_id == root_id)
                .order_by(m.TaskGrant.created_at, m.TaskGrant.id)
            )
            return {
                "root_id": root.id,
                "task": root.task,
                "policy_version": root.policy_version,
                "policy_hash": root.policy_hash,
                "resource": {"type": root.resource_type, "id": root.resource_id},
                "origin": root.origin,
                "user_id": root.user_id,
                "agent_calls": root.agent_calls,
                "tool_calls": root.tool_calls,
                "created_at": root.created_at.isoformat(),
                "expires_at": int(root.expires_at),
                "grants": [
                    {
                        "id": g.id,
                        "parent_id": g.parent_id,
                        "kind": g.kind,
                        "holder": g.holder,
                        "path": g.path,
                        "permissions": g.permissions,
                        "tools": [t["tool"] for t in g.tools],
                        "status": g.status,
                        "uses": g.uses,
                        "revoked_by": g.revoked_by,
                        "revoked_reason": g.revoked_reason,
                    }
                    for g in rows
                ],
            }

    async def prune(self, older_than_days: int) -> int:
        """Deletes whole trees that expired that long ago (``a2agw tasks prune``)."""
        limit = self._clock() - older_than_days * 86400
        async with self._db() as session:
            done = await session.execute(delete(m.TaskRoot).where(m.TaskRoot.expires_at < limit))
        return int(done.rowcount or 0)  # pyright: ignore[reportAttributeAccessIssue]
