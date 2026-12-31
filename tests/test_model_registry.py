"""Model registry manifests: what is refused, and what stops being usable with time."""

from __future__ import annotations

import ast
import copy
import re
from collections.abc import Callable
from datetime import date
from pathlib import Path
from typing import Any

import pytest

from modelgw.cli import main
from modelgw.registry.eligibility import price_is_stale, refusals, warnings
from modelgw.registry.manifests import (
    Documents,
    ManifestError,
    build_registry,
    load_registry,
    read_documents,
)

ROOT = Path(__file__).parent.parent
SAMPLES = ROOT / "model-registry"
LAB = ROOT / "deploy" / "lab" / "model-registry"
TODAY = date(2026, 12, 30)


@pytest.fixture
def docs() -> Documents:
    return copy.deepcopy(read_documents(SAMPLES))


def _build(d: Documents) -> None:
    build_registry(d, allow_fixtures=True)


@pytest.mark.req("MGW-010")
def test_lab_registry_is_valid_and_needs_no_fixtures() -> None:
    reg = load_registry(LAB)
    assert set(reg.profiles) == {"standard", "fast", "advanced", "embedding"}
    usable = {d.id for d in reg.deployments.values() if not refusals(d, TODAY)}
    assert usable == {"lab-gpt-4.1-mini"}


@pytest.mark.req("MGW-010")
def test_fixtures_are_refused_unless_allowed(docs: Documents) -> None:
    _build(docs)
    with pytest.raises(ManifestError, match="fixtures are for tests"):
        build_registry(docs)


def _set(group: str, name: str, /, **values: Any) -> Callable[[Documents], None]:
    return lambda d: d.items[group][name].update(values)


def _limit(profile: str, **values: Any) -> Callable[[Documents], None]:
    return lambda d: d.items["profiles"][profile]["limits"].update(values)


def _drop(kind: str, name: str, key: str) -> Callable[[Documents], None]:
    return lambda d: d.items[kind][name].pop(key)


@pytest.mark.req("MGW-010")
@pytest.mark.parametrize(
    ("change", "message"),
    [
        (_set("models", "fixture-small", surprise=1), "surprise"),
        (_set("models", "fixture-small", dimensions=5), "dimensions"),
        (_drop("models", "fixture-small", "max_output_tokens"), "max_output_tokens"),
        (_set("models", "fixture-small", fixture=False), "retires_on is missing"),
        (_set("prices", "fixture-small", model="nobody"), "unknown model"),
        (_set("prices", "fixture-small", valid_until="2027-02-30"), "is not a day"),
        (_set("prices", "fixture-small", tiers=[]), "tiers"),
        (
            _set(
                "prices",
                "fixture-small",
                tiers=[{"above_input_tokens": 5, "input": 1, "output": 1}],
            ),
            "start at 0",
        ),
        (_set("deployments", "fixture-small", price="fixture-large"), "another model"),
        (_set("deployments", "fixture-small", processing="global"), "another model or kind"),
        (_drop("deployments", "fixture-small", "evaluation"), "needs an evaluation"),
        (_set("deployments", "fixture-small", endpoint="https://x.example"), "endpoint"),
        (_set("deployments", "fixture-small", owner="see https://x.example"), "an address"),
        (_set("profiles", "standard", candidates=["nobody"]), "unknown candidates"),
        (_set("profiles", "standard", callers=["nobody"]), "unknown callers"),
        (_set("profiles", "standard", requires=["image_input"]), "lacks"),
        (_set("profiles", "standard", kind="embedding"), "not for embedding"),
        (_set("profiles", "standard", vector_space="space"), "vector_space"),
        (_limit("standard", max_output_tokens=5000), "above the limit"),
        (_limit("standard", max_attempts=9), "max_attempts"),
        (_limit("careful", max_attempts=1), "at least 2 attempts"),
        (_set("profiles", "careful", candidates=["fixture-large", "fixture-small"]), "rising tier"),
        (_set("profiles", "careful", candidates=["fixture-small"]), "rising tier"),
        (lambda d: d.policy["residency"].pop("restricted"), "restricted"),
    ],
)
def test_bad_manifests_are_refused(
    docs: Documents, change: Callable[[Documents], None], message: str
) -> None:
    change(docs)
    with pytest.raises(ManifestError, match=re.escape(message)):
        _build(docs)


@pytest.mark.req("MGW-010")
def test_a_credential_is_refused_and_not_repeated(docs: Documents) -> None:
    secret = (
        "Bearer " + "eyJhbGciOiJub25lIn0" + "." + "eyJzdWIiOiJ0ZXN0In0" + "." + "c2lnbmF0dXJl" * 2
    )
    docs.items["deployments"]["fixture-small"]["owner"] = secret
    with pytest.raises(ManifestError, match="looks like a credential") as e:
        _build(docs)
    assert "eyJ" not in str(e.value)


@pytest.mark.req("MGW-010")
def test_file_name_must_be_the_id(tmp_path: Path) -> None:
    for path in SAMPLES.rglob("*.yaml"):
        target = tmp_path / path.relative_to(SAMPLES)
        target.parent.mkdir(exist_ok=True)
        target.write_bytes(path.read_bytes())
    (tmp_path / "models" / "fixture-small.yaml").rename(tmp_path / "models" / "other.yaml")
    with pytest.raises(ManifestError, match="file name"):
        load_registry(tmp_path, allow_fixtures=True)


@pytest.mark.req("MGW-012")
def test_time_ends_a_deployment_but_not_the_registry() -> None:
    d = load_registry(LAB).deployments["lab-gpt-4.1-mini"]
    assert refusals(d, date(2027, 3, 31)) == ()
    assert refusals(d, date(2027, 4, 1)) == ("evaluation_expired",)
    assert refusals(d, date(2027, 4, 14)) == ("model_retired", "evaluation_expired")
    assert not price_is_stale(d, date(2027, 3, 31))
    assert price_is_stale(d, date(2027, 4, 1))


@pytest.mark.req("MGW-012")
def test_warnings_come_before_the_end() -> None:
    reg = load_registry(LAB)
    assert not [w for w in warnings(reg, TODAY) if w.startswith("lab-")]
    soon = warnings(reg, date(2027, 3, 1))
    assert any("evaluation (grandfathered) ends on 2027-03-31" in w for w in soon)
    assert "profile standard: no usable deployment" in warnings(reg, date(2027, 4, 1))


@pytest.mark.req("MGW-010")
def test_cost_is_exact_and_rounded_up() -> None:
    price = load_registry(LAB).prices["azure-gpt-4.1-mini-regional"]
    # 600 x 0.44 + 400 x 0.11 + 100 x 1.76 USD per million = 484 micro-USD
    assert price.cost(1000, 100, cached=400) == 484
    assert price.cost(1, 0) == 1
    assert price.cost(0, 0) == 0
    assert price.most(1000, 100) == 616
    with pytest.raises(ValueError, match="add up"):
        price.cost(10, 0, cached=11)


@pytest.mark.req("MGW-010")
def test_long_input_is_billed_at_its_own_tier(docs: Documents) -> None:
    price = build_registry(docs, allow_fixtures=True).prices["fixture-small"]
    assert price.cost(16_000, 0) == 1600  # the limit itself is still the first tier
    assert price.cost(16_001, 0) == 3201


def test_cli(capsys: pytest.CaptureFixture[str]) -> None:
    assert main(["validate", "--registry", str(LAB), "--today", "2027-04-20"]) == 0
    assert "warning: lab-gpt-4.1-mini: model ends on 2027-04-14" in capsys.readouterr().out
    assert main(["validate", "--registry", str(SAMPLES)]) == 1
    assert "invalid: fixtures" in capsys.readouterr().err


# ADR 0018: two services in one repository. This list is the whole of what they share.
SHARED = {
    "a2agw.audit.events",
    "a2agw.dataplane.dlp",
    "a2agw.identity.principal",
    "a2agw.identity.tokens",
    "a2agw.store.db",
    "a2agw.telemetry",
}


def _imports(root: Path) -> set[str]:
    found: set[str] = set()
    for path in root.rglob("*.py"):
        for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
            if isinstance(node, ast.Import):
                found |= {a.name for a in node.names}
            elif isinstance(node, ast.ImportFrom) and node.module:
                found.add(node.module)
    return found


@pytest.mark.req("MGW-001")
def test_the_two_services_stay_apart() -> None:
    assert not {m for m in _imports(ROOT / "src" / "a2agw") if m.split(".")[0] == "modelgw"}
    used = {m for m in _imports(ROOT / "src" / "modelgw") if m.split(".")[0] == "a2agw"}
    assert used <= SHARED
