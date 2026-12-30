"""One JSON line per request on the ``modelgw.audit`` logger.

IDs, names, versions, sizes and codes. Never content, tool arguments or tokens (MGW-004).
"""

from __future__ import annotations

import logging
from collections.abc import Callable
from dataclasses import asdict, dataclass, field
from datetime import UTC, datetime
from typing import Any, Literal

from a2agw.audit.events import canonical_json
from a2agw.identity.principal import Principal

audit_log = logging.getLogger("modelgw.audit")


@dataclass(slots=True)
class ModelEvent:
    event: str
    decision: Literal["allow", "deny", "error"]
    decision_id: str
    reason: str = ""
    caller: str | None = None
    client_id: str | None = None
    user_id: str | None = None
    tenant_id: str | None = None
    trace_id: str | None = None
    correlation_id: str | None = None
    """What the caller wrote. Not proven, opens nothing."""

    profile: str | None = None
    profile_version: int | None = None
    policy_version: int | None = None
    purpose: str | None = None
    data_class: str | None = None
    refused: dict[str, tuple[str, ...]] | None = None
    """Deployments that were not eligible, with the reasons."""

    deployment: str | None = None
    model: str | None = None
    price: str | None = None
    price_version: int | None = None
    usage: dict[str, int] | None = None
    cost_micro_usd: int | None = None
    billed: Literal["yes", "no", "unknown"] | None = None
    """Whether the provider will charge this call."""
    finish_reason: str | None = None
    stream: bool | None = None
    inputs: int | None = None
    """Texts in an embeddings request."""
    provider_error: str | None = None

    detail: dict[str, Any] | None = None
    duration_ms: float | None = None
    time: str = field(default_factory=lambda: datetime.now(UTC).isoformat())

    def of(self, principal: Principal) -> None:
        self.caller = principal.caller
        self.client_id = principal.client_id
        self.user_id = principal.user_id
        self.tenant_id = principal.tenant_id if principal.user_id else None

    def to_json(self) -> str:
        return canonical_json({k: v for k, v in asdict(self).items() if v is not None})


Sink = Callable[[ModelEvent], None]


def log_sink(event: ModelEvent) -> None:
    audit_log.info(event.to_json())
