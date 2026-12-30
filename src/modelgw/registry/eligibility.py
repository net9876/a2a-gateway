"""What the registry alone says about a deployment on a given day (MGW-012).

Dates are judged when a call is made, not when a manifest is merged: a registry stays valid and a
deployment in it stops being used. Everything about one request (caller, data class, size, health,
budget) is decided by routing.
"""

from __future__ import annotations

from datetime import date, timedelta

from modelgw.registry.manifests import Deployment, ModelRegistry

WARN = timedelta(days=60)


def refusals(d: Deployment, today: date) -> tuple[str, ...]:
    """Why nobody may use ``d`` today; empty when the registry has nothing against it. The last
    day named in a manifest still counts, except the provider's retirement day."""
    why: list[str] = []
    if d.state != "approved":
        why.append("suspended" if d.state == "suspended" else "not_approved")
    if d.model.retires_on is not None and today >= d.model.retires_on:
        why.append("model_retired")
    if d.evaluation is None:
        why.append("not_evaluated")
    elif today > d.evaluation.valid_until:
        why.append("evaluation_expired")
    return tuple(why)


def price_is_stale(d: Deployment, today: date) -> bool:
    """A refusal only where a budget is enforced: the call would still work, its cost is unknown."""
    return today > d.price.valid_until


def warnings(registry: ModelRegistry, today: date) -> list[str]:
    """For the operator: what ends soon or has ended, for deployments in use."""
    out: list[str] = []
    for d in sorted(registry.deployments.values(), key=lambda d: d.id):
        if d.state != "approved":
            continue
        ends = [("price", d.price.valid_until)]
        if d.model.retires_on is not None:
            ends.append(("model", d.model.retires_on))
        if d.evaluation is not None:
            ends.append((f"evaluation ({d.evaluation.status})", d.evaluation.valid_until))
        out += [f"{d.id}: {what} ends on {end}" for what, end in ends if end - today <= WARN]
    for p in sorted(registry.profiles.values(), key=lambda p: p.id):
        if all(refusals(registry.deployments[c], today) for c in p.candidates):
            out.append(f"profile {p.id}: no usable deployment")
    return out
