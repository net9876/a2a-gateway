"""What a model gets to see: selection by policy, before every model call (ADR 0017).

Shared by the agents of this repository that call a model; copied into their images. No network,
no clock, no model, and nothing of ``a2agw``.
"""

from agent_context.builder import (
    Built,
    ContextOverflow,
    Item,
    Report,
    build,
    estimate_tokens,
)
from agent_context.policy import ContextPolicy, PolicyError, load_policy

__all__ = [
    "Built",
    "ContextOverflow",
    "ContextPolicy",
    "Item",
    "PolicyError",
    "Report",
    "build",
    "estimate_tokens",
    "load_policy",
]
