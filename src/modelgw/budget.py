"""The ledger this service needs (MGW-025, ADR 0020). It has none of its own.

The shared ledger is a separate piece of work. Until it exists nothing is connected here, and a
profile with ``budget: required`` answers nobody. The tests bring a stand-in.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Protocol


@dataclass(frozen=True, slots=True)
class Reservation:
    id: str
    """One attempt. The same ID twice reserves once."""
    scopes: tuple[str, ...]
    """Everything that pays: ``caller:…``, ``user:…``, ``task:…``. All must have enough."""
    micro_usd: int
    """The most the attempt can cost."""


class BudgetRefused(Exception):
    def __init__(self, scope: str) -> None:
        super().__init__(scope)
        self.scope = scope
        """``caller``, ``user`` or ``task``."""


class Ledger(Protocol):
    async def reserve(self, r: Reservation) -> None:
        """In one step for all scopes, or ``BudgetRefused`` and nothing is reserved."""
        ...

    async def settle(self, id: str, micro_usd: int | None) -> None:
        """What it did cost. None: nobody knows, so all of it stays spent."""
        ...

    async def release(self, id: str) -> None:
        """The provider certainly did not run the model."""
        ...
