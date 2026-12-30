"""Which deployments may answer a request, and why the others may not (MGW-020).

A pure function of the request, the registry, the day and what ``connection`` says of the moment.
The first one left is used.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from datetime import date

from modelgw.registry.eligibility import price_is_stale, refusals
from modelgw.registry.manifests import (
    DATA_CLASSES,
    Caller,
    DataClass,
    Deployment,
    ModelRegistry,
    Profile,
)


@dataclass(frozen=True, slots=True)
class Need:
    data_class: DataClass
    purpose: str
    capabilities: frozenset[str] = frozenset()
    input_tokens: Mapping[str, int] = field(default_factory=dict[str, int])
    """By the name of the tokenizer."""
    longest: Mapping[str, int] = field(default_factory=dict[str, int])
    """The longest single text of an embeddings request, which must fit by itself."""
    output_tokens: int = 0
    spent: int = 0
    """Micro-USD of the attempts before."""
    min_tier: int = 0
    tried: frozenset[str] = frozenset()

    def tokens(self, d: Deployment) -> int:
        return self.input_tokens.get(d.model.tokenizer, 0)

    def fits(self, d: Deployment) -> bool:
        if self.longest:
            return self.longest[d.model.tokenizer] <= d.model.max_input_tokens
        return self.tokens(d) <= room(d, self.output_tokens)

    def most(self, d: Deployment) -> int:
        """The most a call can cost: what is reserved for it."""
        return d.price.most(self.tokens(d), self.output_tokens)


def room(d: Deployment, output_tokens: int) -> int:
    """The longest request that leaves space for the answer."""
    return min(d.model.max_input_tokens, d.model.context_tokens - output_tokens)


def higher(a: DataClass, b: DataClass | None) -> DataClass:
    """A request may raise the class its caller is registered with, never lower it."""
    return DATA_CLASSES[max(DATA_CLASSES.index(a), DATA_CLASSES.index(b or a))]


def usable_profile(registry: ModelRegistry, caller: Caller, name: str) -> Profile | None:
    profile = registry.profiles.get(name)
    return profile if profile is not None and caller.id in profile.callers else None


def select(
    registry: ModelRegistry,
    profile: Profile,
    need: Need,
    today: date,
    connection: Callable[[Deployment], str | None],
) -> tuple[list[Deployment], dict[str, tuple[str, ...]]]:
    """Eligible deployments, best first, and the reasons against the rest.
    ``connection`` says what the service itself has against one."""
    eligible: list[Deployment] = []
    refused: dict[str, tuple[str, ...]] = {}
    for name in profile.candidates:
        d = registry.deployments[name]
        why = list(refusals(d, today))
        if DATA_CLASSES.index(need.data_class) > DATA_CLASSES.index(d.max_data_class):
            why.append("data_class")
        if d.processing not in registry.residency[need.data_class]:
            why.append("residency")
        if need.purpose not in d.purposes:
            why.append("purpose")
        if need.capabilities - d.model.capabilities:
            why.append("capability")
        if name in need.tried:
            why.append("tried")
        if d.model.tier < need.min_tier:
            why.append("lower_tier")
        if profile.min_score is not None:
            score = d.evaluation.score if d.evaluation else None
            if score is None or score < profile.min_score:
                why.append("quality")
        if not need.fits(d):
            why.append("context")
        if need.spent + need.most(d) > profile.max_cost:
            why.append("cost_limit")
        if profile.budget_required and price_is_stale(d, today):
            why.append("price_stale")
        if (problem := connection(d)) is not None:
            why.append(problem)
        if why:
            refused[name] = tuple(why)
        else:
            eligible.append(d)
    if profile.mode == "rules":  # stable: the profile's order decides between equals
        eligible.sort(key=need.most)
    return eligible, refused
