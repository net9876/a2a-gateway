"""The simulated comparison of routing strategies: reproducible, and honest about what it is."""

from __future__ import annotations

import asyncio
import sys
from dataclasses import replace
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))
import evaluate_routing as ev  # noqa: E402  # pyright: ignore[reportMissingImports]

from modelgw.registry.manifests import Mode  # noqa: E402

pytestmark = pytest.mark.req("MGW-027")
Runs = dict[str, dict[str, ev.Outcome]]


@pytest.fixture(scope="module")
def suite() -> ev.Suite:
    return ev.load()


@pytest.fixture(scope="module")
def evaluated(suite: ev.Suite) -> dict[str, list[ev.Outcome]]:
    with pytest.MonkeyPatch.context() as patch:
        patch.setenv("MODELGW_CALLER_DEMO_AGENT_CLIENT_ID", "")  # the run sets it
        return asyncio.run(ev.evaluate(suite))


@pytest.fixture(scope="module")
def runs(evaluated: dict[str, list[ev.Outcome]]) -> Runs:
    return {name: {o.case: o for o in got} for name, got in evaluated.items()}


def _small(suite: ev.Suite, *how: str) -> list[ev.Case]:
    return [c for c in suite.cases if c.simulate.get("small") in how]


def test_the_report_can_be_reproduced(
    suite: ev.Suite, evaluated: dict[str, list[ev.Outcome]]
) -> None:
    text = ev.report(suite, evaluated)
    assert ev.REPORT.read_text(encoding="utf-8") == text
    assert "SIMULATED" in text.splitlines()[0]


def test_a_model_that_is_right_gets_every_case(suite: ev.Suite) -> None:
    perfect = replace(suite, cases=[replace(c, simulate={}) for c in suite.cases])
    with pytest.MonkeyPatch.context() as patch:
        patch.setenv("MODELGW_CALLER_DEMO_AGENT_CLIENT_ID", "")
        got = asyncio.run(ev.run(perfect, ev.STRATEGIES["small only"]))
    assert [o.case for o in got if not o.success] == []


def test_the_cascade_repairs_form_and_nothing_else(suite: ev.Suite, runs: Runs) -> None:
    broken, wrong = _small(suite, "malformed"), _small(suite, "wrong")
    assert broken and wrong
    assert all(runs["cascade"][c.id].success for c in broken)
    assert not any(runs["small only"][c.id].success for c in broken)
    assert not any(runs["cascade"][c.id].success for c in wrong)


def test_a_second_candidate_survives_an_outage(runs: Runs) -> None:
    assert not runs["small only"]["small-down"].success
    for name in ("rules", "cascade"):
        assert runs[name]["small-down"].success
        assert runs[name]["small-down"].attempts["fallback"] == 1


def test_rules_follow_the_purpose(suite: ev.Suite, runs: Runs) -> None:
    for c in suite.cases:
        if "down" not in c.simulate.values():
            want = ev.SMALL if c.purpose == ev.SELECT else ev.LARGE
            assert runs["rules"][c.id].deployment == want


def test_meaning_and_learning_are_not_modes_of_the_gateway() -> None:
    assert set(Mode.__args__) == {"static", "rules", "cascade"}
    assert {p["mode"] for s in ev.STRATEGIES.values() for p in s.values()} <= set(Mode.__args__)
