"""One JSON line per request on the ``modelgw.audit`` logger.

IDs, names, versions, sizes and codes. Never content, tool arguments or tokens (MGW-004).
"""

from __future__ import annotations

import logging
import time
from collections.abc import Callable
from dataclasses import asdict, dataclass, field
from datetime import UTC, datetime
from typing import Any, Literal

from a2agw.audit.events import canonical_json
from a2agw.identity.principal import Principal

audit_log = logging.getLogger("modelgw.audit")


Billed = Literal["yes", "no", "unknown"]


@dataclass(slots=True)
class Attempt:
    """One call to a provider."""

    why: str
    """first, fallback, downgrade or step_up."""
    deployment: str
    model: str
    price: str
    price_version: int
    billed: Billed = "unknown"
    """Whether the provider will charge it. Unknown until it says otherwise, also if we are cut
    off."""
    usage: dict[str, int] | None = None
    cost_micro_usd: int | None = None
    provider_error: str | None = None
    check: str | None = None
    """What is wrong with the form of the answer."""
    reserved_micro_usd: int | None = None
    ledger: str | None = None
    """``settled``, ``released``, ``unknown`` (all of it stays spent) or ``failed``."""
    after_ms: float | None = None
    """When it started, counted from the start of the request."""
    duration_ms: float | None = None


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

    grant: str | None = None
    root_id: str | None = None
    task: str | None = None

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
    """All attempts together. None if it is not known."""
    billed: Billed | None = None
    attempts: list[Attempt] = field(default_factory=list[Attempt])
    """The fields above are those of the answer, or of the last attempt if there was none."""
    escalated_from: str | None = None
    finish_reason: str | None = None
    stream: bool | None = None
    inputs: int | None = None
    """Texts in an embeddings request."""
    provider_error: str | None = None

    detail: dict[str, Any] | None = None
    first_piece_ms: float | None = None
    """Of a stream."""
    duration_ms: float | None = None
    began: float = field(default_factory=time.monotonic)
    """On this process's clock; not written."""
    time: str = field(default_factory=lambda: datetime.now(UTC).isoformat())

    def of(self, principal: Principal) -> None:
        self.caller = principal.caller
        self.client_id = principal.client_id
        self.user_id = principal.user_id
        self.tenant_id = principal.tenant_id if principal.user_id else None

    def show(self, a: Attempt) -> None:
        self.deployment, self.model = a.deployment, a.model
        self.price, self.price_version = a.price, a.price_version
        self.usage, self.provider_error = a.usage, a.provider_error
        billed = {x.billed for x in self.attempts}
        self.billed = "unknown" if "unknown" in billed else "yes" if "yes" in billed else "no"
        costs = [x.cost_micro_usd or 0 for x in self.attempts if x.billed == "yes"]
        self.cost_micro_usd = sum(costs) if self.billed == "yes" else None

    def to_json(self) -> str:
        d = {k: v for k, v in asdict(self).items() if v is not None and k != "began"}
        d["attempts"] = [{k: v for k, v in a.items() if v is not None} for a in d["attempts"]]
        if len(self.attempts) < 2 and not any(a.ledger for a in self.attempts):  # all said above
            del d["attempts"]
        return canonical_json(d)


Sink = Callable[[ModelEvent], None]


def log_sink(event: ModelEvent) -> None:
    audit_log.info(event.to_json())
