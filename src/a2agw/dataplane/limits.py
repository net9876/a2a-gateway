"""Rate values (BUD-001). Ported from MCP Gateway ``dataplane/limits.py``.

Rates are written ``"<count>/<period>"`` with period ``s``, ``min`` or ``h``, for example
``"60/min"``: a token bucket with capacity ``count`` (the burst) refilled at ``count`` per
period (the sustained rate). Counting happens in :mod:`a2agw.dataplane.admission`.
"""

from __future__ import annotations

import re
from dataclasses import dataclass

_RATE = re.compile(r"^\s*(\d+)\s*/\s*(s|sec|second|min|minute|h|hour)\s*$")
_PERIOD = {"s": 1, "sec": 1, "second": 1, "min": 60, "minute": 60, "h": 3600, "hour": 3600}


@dataclass(frozen=True)
class Rate:
    count: int
    seconds: float

    @classmethod
    def parse(cls, text: str) -> Rate:
        m = _RATE.match(text)
        if not m or int(m.group(1)) <= 0:
            raise ValueError(f"invalid rate '{text}', expected e.g. '60/min'")
        return cls(int(m.group(1)), float(_PERIOD[m.group(2)]))

    def __str__(self) -> str:
        unit = {1: "s", 60: "min", 3600: "h"}.get(int(self.seconds), f"{self.seconds}s")
        return f"{self.count}/{unit}"
