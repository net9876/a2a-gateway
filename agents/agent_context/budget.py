"""The one connection between model calls and a shared budget (CTX-006).

The ledger itself lives elsewhere and is shared by all agents of a business task. There is none
here: ``Unmetered`` accepts everything, and a policy with ``"budget": "required"`` refuses it.
"""

from __future__ import annotations

from typing import Protocol


class BudgetExceeded(Exception):
    """The ledger refused, or could not be asked. Nothing may be sent."""


class Budget(Protocol):
    @property
    def enforces(self) -> bool: ...

    async def reserve(self, task: str, call: str, tokens: int) -> None:
        """Raises ``BudgetExceeded``. The same ``call`` twice reserves once."""
        ...

    async def settle(self, task: str, call: str, used: int | None) -> None:
        """``None``: use unknown, the whole reservation counts as used."""
        ...


class Unmetered:
    enforces = False

    async def reserve(self, task: str, call: str, tokens: int) -> None:
        return None

    async def settle(self, task: str, call: str, used: int | None) -> None:
        return None
