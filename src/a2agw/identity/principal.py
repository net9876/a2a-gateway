"""The authenticated caller, as the rest of the gateway sees it. Holds no token material."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Literal

PrincipalKind = Literal["agent", "user"]


@dataclass(frozen=True, slots=True)
class Principal:
    kind: PrincipalKind
    client_id: str
    """Calling application (``azp``/``appid``)."""
    caller: str | None = None
    """Registered caller name, for ``agent`` principals."""
    user_id: str | None = None
    """User object ID (``oid``), for ``user`` principals."""
    roles: frozenset[str] = field(default_factory=frozenset[str])

    @property
    def key(self) -> str:
        """Stable owner key for tasks and contexts (TSK-001)."""
        if self.kind == "user":
            return f"user:{self.user_id}@{self.client_id}"
        return f"agent:{self.client_id}"
