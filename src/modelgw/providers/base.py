"""What every adapter offers and what it may say when a call fails."""

from __future__ import annotations

from collections.abc import AsyncIterator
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


@dataclass(frozen=True, slots=True)
class Piece:
    """A part of a streamed answer. Each has only what is new."""

    model: str | None = None
    delta: dict[str, Any] | None = None
    finish_reason: str | None = None
    usage: Usage | None = None


@dataclass(frozen=True, slots=True)
class Vectors:
    model: str
    data: list[Any]
    """One per input, in its order: numbers, or base64 of 32-bit floats."""
    input_tokens: int | None


class Adapter(Protocol):
    def expects(self, deployment: Deployment) -> str:
        """The name in the answer of the registered model and version."""
        ...

    def supports(self, body: dict[str, Any]) -> bool:
        """Whether every condition in the request can be passed on. None is ever dropped."""
        ...

    async def chat(
        self, deployment: Deployment, address: str, body: dict[str, Any], max_output_tokens: int
    ) -> Answer: ...

    def stream(
        self, deployment: Deployment, address: str, body: dict[str, Any], max_output_tokens: int
    ) -> AsyncIterator[Piece]:
        """Ends normally only if the provider said that the answer is complete."""
        ...

    async def embed(
        self, deployment: Deployment, address: str, inputs: list[str], encoding: str
    ) -> Vectors: ...
