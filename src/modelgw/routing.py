"""Which deployments may answer a request, and why the others may not (MGW-020).

A pure function of the request, the registry and the day. The first one left is used.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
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
    """Eligible deployments in the profile's order, and the reasons against the rest.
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
        if profile.budget_required and price_is_stale(d, today):
            why.append("price_stale")
        if (problem := connection(d)) is not None:
            why.append(problem)
        if why:
            refused[name] = tuple(why)
        else:
            eligible.append(d)
    return eligible, refused
