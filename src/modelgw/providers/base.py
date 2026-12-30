"""What every adapter offers and what it may say when a call fails."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Literal, Protocol

from modelgw.registry.manifests import Deployment

Failure = Literal["throttled", "unavailable", "refused", "content_filtered", "context_overflow"]


class ProviderError(Exception):
    def __init__(
        self, kind: Failure, *, billed: Literal["no", "unknown"], retry_after: int | None = None
    ) -> None:
        """``billed`` is ``no`` only if the provider certainly did not run the model."""
        super().__init__(kind)
        self.kind: Failure = kind
        self.billed: Literal["no", "unknown"] = billed
        self.retry_after = retry_after


@dataclass(frozen=True, slots=True)
class Usage:
    input_tokens: int
    output_tokens: int
    """Reasoning included."""
    cached_input_tokens: int = 0
    cache_write_tokens: int = 0
    reasoning_tokens: int = 0


@dataclass(frozen=True, slots=True)
class Answer:
    model: str
    """As the provider names what answered; compared with the registry (MGW-014)."""
    choice: dict[str, Any]
    """``finish_reason`` and ``message``, only fields of the contract."""
    usage: Usage | None
    """None: the provider did not say, so the cost is unknown."""


class Adapter(Protocol):
    def expects(self, deployment: Deployment) -> str:
        """The name in the answer of the registered model and version."""
        ...

    async def chat(
        self, deployment: Deployment, address: str, body: dict[str, Any], max_output_tokens: int
    ) -> Answer: ...
