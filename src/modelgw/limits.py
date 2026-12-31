"""How much and whether: caller limits, provider quotas and a circuit breaker (ADR 0020).

Kept in memory, so each replica counts for itself. With several replicas a caller can reach its
limit once per replica. These limits bound a mistake; they are not a budget.
"""

from __future__ import annotations

import math
import time
from collections import deque
from collections.abc import Callable, Generator
from contextlib import contextmanager
from dataclasses import dataclass, field

from modelgw.errors import GatewayError
from modelgw.registry.manifests import Caller, Deployment

WINDOW = 60.0
TEMPORARY = frozenset({"quota", "circuit_open"})
"""Reasons that pass by themselves."""


@dataclass(slots=True)
class Use:
    at: float
    tokens: int


@dataclass(slots=True)
class _Health:
    uses: deque[Use] = field(default_factory=deque[Use])
    failures: int = 0
    open_until: float = 0.0


class Limits:
    def __init__(
        self,
        *,
        failures: int = 3,
        open_seconds: float = 30.0,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._failures = failures
        self._open_seconds = open_seconds
        self._clock = clock
        self._requests: dict[str, deque[float]] = {}
        self._running: dict[str, int] = {}
        self._health: dict[str, _Health] = {}

    @contextmanager
    def slot(self, caller: Caller) -> Generator[None]:
        """One request of a caller. Refused ones count too: they are work as well."""
        now = self._clock()
        times = self._requests.setdefault(caller.id, deque())
        while times and times[0] <= now - WINDOW:
            times.popleft()
        if len(times) >= caller.requests_per_minute:
            raise GatewayError(
                "rate_limited",
                "Too many requests from this caller.",
                reason="caller_rate",
                retry_after=_up(times[0] + WINDOW - now),
            )
        if self._running.get(caller.id, 0) >= caller.concurrent:
            raise GatewayError(
                "rate_limited",
                "Too many requests of this caller at the same time.",
                reason="caller_concurrency",
                retry_after=1,
            )
        times.append(now)
        self._running[caller.id] = self._running.get(caller.id, 0) + 1
        try:
            yield
        finally:
            self._running[caller.id] -= 1

    def refusal(self, d: Deployment, tokens: int) -> tuple[str, int] | None:
        """Why ``d`` should not be asked now, and for how many seconds."""
        h = self._of(d)
        now = self._clock()
        if h.open_until > now:
            return "circuit_open", _up(h.open_until - now)
        if not h.uses:  # one request is always tried, however large
            return None
        full = sum(u.tokens for u in h.uses) + tokens > d.tokens_per_minute
        if full or (d.requests_per_minute or math.inf) <= len(h.uses):
            return "quota", _up(h.uses[0].at + WINDOW - now)
        return None

    def begin(self, d: Deployment, tokens: int) -> Use:
        """Counted with an estimate; the caller of this corrects ``tokens`` when it is known."""
        use = Use(self._clock(), tokens)
        self._of(d).uses.append(use)
        return use

    def worked(self, d: Deployment) -> None:
        self._of(d).failures = 0

    def failed(self, d: Deployment, retry_after: int | None = None) -> None:
        """No answer. After a pause one more failure is enough to open again."""
        h = self._of(d)
        h.failures += 1
        if retry_after is not None:  # the provider said how long
            h.open_until = max(h.open_until, self._clock() + retry_after)
        elif h.failures >= self._failures:
            h.open_until = self._clock() + self._open_seconds

    def _of(self, d: Deployment) -> _Health:
        h = self._health.setdefault(d.id, _Health())
        while h.uses and h.uses[0].at <= self._clock() - WINDOW:
            h.uses.popleft()
        return h


def _up(seconds: float) -> int:
    return max(1, math.ceil(seconds))
