"""The authenticated caller, as the rest of the gateway sees it. Holds no token material."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Literal

PrincipalKind = Literal["agent", "user", "agent_for_user"]


@dataclass(frozen=True, slots=True)
class Principal:
    kind: PrincipalKind
    client_id: str
    """Calling application (``azp``/``appid``)."""
    caller: str | None = None
    """Registered caller name, for ``agent`` and ``agent_for_user`` principals."""
    user_id: str | None = None
    """User object ID (``oid``), for ``user`` and ``agent_for_user`` principals."""
    roles: frozenset[str] = field(default_factory=frozenset[str])
    """The caller's app roles for ``agent``, else the user's."""
    tenant_id: str | None = None
    """Tenant of the user: an object ID is unique only within one."""
    expires_at: float | None = None
    """When the caller's token expires; nothing derived from it lives longer."""

    @property
    def key(self) -> str:
        """Stable owner key for tasks and contexts (TSK-001)."""
        if self.kind == "user":
            return f"user:{self.user_id}@{self.client_id}"
        if self.kind == "agent_for_user":  # never shared between users of one caller (ADR 0015)
            return f"user:{self.tenant_id}/{self.user_id}@{self.client_id}"
        return f"agent:{self.client_id}"
