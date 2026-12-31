"""Model registry manifests: YAML files reviewed in Git (MGW-010, ADR 0019).

``models/``, ``prices/``, ``deployments/``, ``profiles/`` and ``callers/`` hold one document per
file, named like its ``id``. ``policy.yaml`` says where data of each class may be processed.

An address or a credential never belongs here: a deployment names an endpoint, and the service's
configuration knows the address. Money is an integer, micro-USD per million tokens.
"""

from __future__ import annotations

import os
from collections.abc import Iterator, Mapping
from dataclasses import dataclass, field, replace
from datetime import date
from pathlib import Path
from typing import Any, Literal, cast

import jsonschema
import yaml
from jsonschema import exceptions as schema_errors

from a2agw.dataplane.dlp import redact_json

State = Literal["pending", "approved", "suspended", "retired"]
Mode = Literal["static", "rules", "cascade"]
Kind = Literal["generation", "embedding"]
Processing = Literal["region", "us", "eu", "global"]
"""Where the provider may process a request, by the deployment's type."""
DataClass = Literal["public", "internal", "confidential", "restricted"]
DATA_CLASSES: tuple[DataClass, ...] = ("public", "internal", "confidential", "restricted")
"""Lowest first."""

_ID = r"^[a-z0-9][a-z0-9.-]{1,63}$"
_PURPOSE = r"^[a-z][a-z0-9-]{1,39}$"
_DATE = r"^\d{4}-\d{2}-\d{2}$"
_CAPABILITIES = [
    "tools",
    "parallel_tools",
    "structured_output",
    "streaming",
    "reasoning",
    "image_input",
]


def _object(required: dict[str, Any], optional: dict[str, Any] | None = None) -> dict[str, Any]:
    return {
        "type": "object",
        "additionalProperties": False,
        "required": list(required),
        "properties": {**required, **(optional or {})},
    }


def _list(item: dict[str, Any], minimum: int = 1) -> dict[str, Any]:
    return {
        "type": "array",
        "minItems": minimum,
        "maxItems": 50,
        "uniqueItems": True,
        "items": item,
    }


_TEXT = {"type": "string", "minLength": 1, "maxLength": 500}
_NAME = {"type": "string", "pattern": _ID}
_DAY = {"type": "string", "pattern": _DATE}
_VERSION = {"type": "integer", "minimum": 1, "maximum": 1_000_000}
_COUNT = {"type": "integer", "minimum": 1, "maximum": 100_000_000}
_MONEY = {"type": "integer", "minimum": 0, "maximum": 1_000_000_000}
_PLACE = {"enum": ["region", "us", "eu", "global"]}
_SOURCES = _list({"type": "string", "pattern": "^https://"})
_CLASS = {"enum": list(DATA_CLASSES)}

SCHEMAS: dict[str, dict[str, Any]] = {
    "models": _object(
        {
            "id": _NAME,
            "family": _TEXT,
            "version": _TEXT,
            "provider": {"enum": ["azure-openai", "bedrock"]},
            "kind": {"enum": ["generation", "embedding"]},
            # Reviewed rank of answer quality. A fallback never goes to a lower one unasked.
            "tier": {"type": "integer", "minimum": 1, "maximum": 5},
            "capabilities": _list({"enum": _CAPABILITIES}, 0),
            "tokenizer": {"enum": ["o200k_base", "cl100k_base", "provider"]},
            "max_input_tokens": _COUNT,
            "sources": _SOURCES,
            "checked_on": _DAY,
        },
        {
            "context_tokens": _COUNT,
            "max_output_tokens": _COUNT,
            "dimensions": _COUNT,
            "retires_on": _DAY,
            # The provider allows tools only without reasoning (documented for GPT-5.6).
            "tools_without_reasoning_only": {"type": "boolean"},
            # Not a real model or not checked against its provider: tests and local runs only.
            "fixture": {"type": "boolean"},
        },
    ),
    "prices": _object(
        {
            "id": _NAME,
            "version": _VERSION,
            "model": _NAME,
            "processing": _PLACE,
            "unit": {"const": "micro-usd-per-million-tokens"},
            # One entry for each length of input. The whole request is billed at the last entry
            # whose limit its input exceeds.
            "tiers": {
                "type": "array",
                "minItems": 1,
                "maxItems": 5,
                "items": _object(
                    {
                        "above_input_tokens": {"type": "integer", "minimum": 0},
                        "input": _MONEY,
                        "output": _MONEY,
                    },
                    {"cached_input": _MONEY, "cache_write": _MONEY},
                ),
            },
            "sources": _SOURCES,
            "checked_on": _DAY,
            "valid_until": _DAY,
        }
    ),
    "deployments": _object(
        {
            "id": _NAME,
            "owner": _TEXT,
            "state": {"enum": ["pending", "approved", "suspended", "retired"]},
            "model": _NAME,
            "price": _NAME,
            "endpoint": _NAME,
            "provider_deployment": {"type": "string", "pattern": "^[A-Za-z0-9][A-Za-z0-9._:-]*$"},
            "region": {"type": "string", "pattern": "^[a-z0-9-]{2,40}$"},
            "processing": _PLACE,
            "max_data_class": _CLASS,
            "purposes": _list({"type": "string", "pattern": _PURPOSE}),
            "quota": _object({"tokens_per_minute": _COUNT}, {"requests_per_minute": _COUNT}),
        },
        {
            "evaluation": {
                "oneOf": [
                    _object(
                        {
                            "status": {"const": "passed"},
                            "reference": _TEXT,
                            "score": {"type": "integer", "minimum": 0, "maximum": 1000},
                            "evaluated_on": _DAY,
                            "valid_until": _DAY,
                        }
                    ),
                    # In use before there was a registry; needs a real evaluation by the date.
                    _object(
                        {
                            "status": {"const": "grandfathered"},
                            "reason": _TEXT,
                            "valid_until": _DAY,
                        }
                    ),
                ]
            }
        },
    ),
    "profiles": _object(
        {
            "id": _NAME,
            "version": _VERSION,
            "owner": _TEXT,
            "description": _TEXT,
            "kind": {"enum": ["generation", "embedding"]},
            "mode": {"enum": ["static", "rules", "cascade"]},
            "candidates": _list(_NAME),
            "callers": _list(_NAME),
            "budget": {"enum": ["measure", "required"]},
            "limits": _object(
                {
                    "max_attempts": {"type": "integer", "minimum": 1, "maximum": 3},
                    "deadline_seconds": {"type": "integer", "minimum": 1, "maximum": 600},
                    "max_cost_micro_usd": _COUNT,
                },
                {
                    "max_output_tokens": _COUNT,
                    # One attempt, while another candidate could still be asked.
                    "attempt_seconds": {"type": "integer", "minimum": 1, "maximum": 600},
                },
            ),
        },
        {
            "requires": _list({"enum": _CAPABILITIES}),
            "allow_downgrade": {"type": "boolean"},
            # For mode "rules": measured task success, per thousand.
            "min_score": {"type": "integer", "minimum": 0, "maximum": 1000},
            # Name an index stores with its vectors. Vectors of two spaces never mix.
            "vector_space": _NAME,
        },
    ),
    "callers": _object(
        {
            "id": _NAME,
            "description": _TEXT,
            "client_id_env": {"type": "string", "pattern": "^[A-Z][A-Z0-9_]*$"},
            "on_behalf_of": {"type": "boolean"},
            # The highest class this application handles. A request can raise it, never lower it.
            "data_class": _CLASS,
            "purposes": _list({"type": "string", "pattern": _PURPOSE}),
            # Per replica (ADR 0020). They bound a mistake; they are not a budget.
            "limits": _object({"requests_per_minute": _COUNT, "concurrent": _COUNT}),
        },
        {
            # Its name at the A2A Gateway: the agent, or the application that starts tasks.
            # Without it the caller cannot present a grant.
            "holder": _NAME,
        },
    ),
}
POLICY_SCHEMA = _object(
    {
        "version": _VERSION,
        "residency": _object({c: _list(_PLACE, 0) for c in DATA_CLASSES}),
    }
)


class ManifestError(ValueError):
    """The registry is not valid. The text names a file and a field, never a found secret."""


@dataclass(frozen=True, slots=True)
class Model:
    id: str
    family: str
    version: str
    provider: Literal["azure-openai", "bedrock"]
    kind: Kind
    tier: int
    capabilities: frozenset[str]
    tokenizer: str
    max_input_tokens: int
    context_tokens: int
    """Input, answer and reasoning together."""
    max_output_tokens: int
    dimensions: int | None
    retires_on: date | None
    tools_without_reasoning_only: bool
    fixture: bool


@dataclass(frozen=True, slots=True)
class Rates:
    """Micro-USD per million tokens."""

    above_input_tokens: int
    input: int
    output: int
    cached_input: int
    cache_write: int


@dataclass(frozen=True, slots=True)
class Price:
    id: str
    version: int
    model: str
    processing: Processing
    tiers: tuple[Rates, ...]
    valid_until: date

    def rates(self, input_tokens: int) -> Rates:
        above = [t for t in self.tiers if input_tokens > t.above_input_tokens]
        return above[-1] if above else self.tiers[0]

    def cost(self, input_tokens: int, output_tokens: int, cached: int = 0, written: int = 0) -> int:
        """Micro-USD, rounded up. ``cached`` and ``written`` are parts of ``input_tokens``."""
        if min(input_tokens, output_tokens, cached, written) < 0 or cached + written > input_tokens:
            raise ValueError("token counts do not add up")
        r = self.rates(input_tokens)
        plain = input_tokens - cached - written
        total = (
            plain * r.input
            + cached * r.cached_input
            + written * r.cache_write
            + output_tokens * r.output
        )
        return -(-total // 1_000_000)

    def most(self, input_tokens: int, output_tokens: int) -> int:
        """The most such a call can cost, whatever is cached: what to reserve."""
        r = self.rates(input_tokens)
        dearest = max(r.input, r.cached_input, r.cache_write)
        return -(-(input_tokens * dearest + output_tokens * r.output) // 1_000_000)


@dataclass(frozen=True, slots=True)
class Evaluation:
    status: Literal["passed", "grandfathered"]
    valid_until: date
    score: int | None = None
    """Task success in the evaluation, per thousand. None: never measured."""


@dataclass(frozen=True, slots=True)
class Deployment:
    id: str
    state: State
    model: Model
    price: Price
    endpoint: str
    provider_deployment: str
    region: str
    processing: Processing
    max_data_class: DataClass
    purposes: frozenset[str]
    tokens_per_minute: int
    requests_per_minute: int | None
    evaluation: Evaluation | None


@dataclass(frozen=True, slots=True)
class Profile:
    id: str
    version: int
    kind: Kind
    mode: Mode
    candidates: tuple[str, ...]
    """Deployment IDs, preferred first."""
    callers: frozenset[str]
    budget_required: bool
    max_attempts: int
    deadline_seconds: int
    max_cost: int
    """Micro-USD for one request, all attempts together."""
    max_output_tokens: int | None
    requires: frozenset[str]
    allow_downgrade: bool
    min_score: int | None
    """Mode "rules": the cheapest candidate that measured at least this."""
    attempt_seconds: int | None
    vector_space: str | None


@dataclass(frozen=True, slots=True)
class Caller:
    id: str
    client_id_env: str
    on_behalf_of: bool
    data_class: DataClass
    purposes: frozenset[str]
    requests_per_minute: int
    concurrent: int
    holder: str | None

    def client_id(self) -> str | None:
        return os.environ.get(self.client_id_env) or None


@dataclass(frozen=True, slots=True)
class ModelRegistry:
    policy_version: int
    residency: Mapping[DataClass, frozenset[str]]
    models: Mapping[str, Model]
    prices: Mapping[str, Price]
    deployments: Mapping[str, Deployment]
    profiles: Mapping[str, Profile]
    callers: Mapping[str, Caller]
    suspended: frozenset[tuple[str, str]] = frozenset()
    """Kill switch: (deployment, model, profile or caller; its ID)."""

    def with_suspensions(self, stopped: frozenset[tuple[str, str]]) -> ModelRegistry:
        def one(d: Deployment) -> Deployment:
            hit = ("deployment", d.id) in stopped or ("model", d.model.id) in stopped
            return replace(d, state="suspended") if hit and d.state == "approved" else d

        deployments = {k: one(d) for k, d in self.deployments.items()}
        return replace(self, deployments=deployments, suspended=stopped)


@dataclass(frozen=True, slots=True)
class Documents:
    """Raw documents by kind and ID, as in the files; the database keeps the same."""

    policy: dict[str, Any]
    items: dict[str, dict[str, dict[str, Any]]] = field(
        default_factory=dict[str, dict[str, dict[str, Any]]]
    )


def _plain(value: Any) -> Any:
    """YAML reads an unquoted day as a date; everything after this sees text."""
    if isinstance(value, dict):
        return {str(k): _plain(v) for k, v in cast(dict[Any, Any], value).items()}
    if isinstance(value, list):
        return [_plain(v) for v in cast(list[Any], value)]
    return value.isoformat() if isinstance(value, date) else value


def _load(path: Path) -> dict[str, Any]:
    try:
        data = _plain(yaml.safe_load(path.read_text(encoding="utf-8")))
    except (OSError, yaml.YAMLError) as e:
        raise ManifestError(f"{path.name}: not readable: {type(e).__name__}") from None
    if not isinstance(data, dict):
        raise ManifestError(f"{path.name}: not a mapping")
    return cast(dict[str, Any], data)


def _strings(value: Any, path: str) -> Iterator[tuple[str, str]]:
    if isinstance(value, dict):
        for k, v in cast(dict[str, Any], value).items():
            yield from _strings(v, f"{path}/{k}")
    elif isinstance(value, list):
        for v in cast(list[Any], value):
            yield from _strings(v, path)
    elif isinstance(value, str):
        yield path, value


def _check(source: str, doc: dict[str, Any], schema: dict[str, Any]) -> None:
    found = redact_json(doc, "")[1]  # first, so that no schema error quotes a secret
    if found.count:
        raise ManifestError(f"{source}: looks like a credential ({', '.join(found.rules)})")
    # Not jsonschema.validate: it checks the schema itself again for each document.
    validator: Any = jsonschema.Draft202012Validator(schema)
    e = cast(
        jsonschema.ValidationError | None,
        cast(Any, schema_errors).best_match(validator.iter_errors(doc)),
    )
    if e is not None:
        where = "/".join(str(p) for p in e.absolute_path) or "(root)"
        raise ManifestError(f"{source}: {where}: {e.message}")
    for path, text in _strings(doc, ""):
        if "://" in text and path not in ("/sources", "/evaluation/reference"):
            raise ManifestError(f"{source}: {path[1:]}: an address does not belong in a manifest")


def read_documents(root: Path) -> Documents:
    items: dict[str, dict[str, dict[str, Any]]] = {}
    for kind, schema in SCHEMAS.items():
        items[kind] = {}
        for path in sorted((root / kind).glob("*.yaml")):
            doc = _load(path)
            _check(f"{kind}/{path.name}", doc, schema)
            if path.stem != doc["id"]:
                raise ManifestError(f"{kind}/{path.name}: the file name must be <id>.yaml")
            items[kind][doc["id"]] = doc
    return Documents(policy=_load(root / "policy.yaml"), items=items)


def _day(source: str, text: str) -> date:
    try:
        return date.fromisoformat(text)
    except ValueError:
        raise ManifestError(f"{source}: {text} is not a day") from None


def _model(source: str, d: dict[str, Any]) -> Model:
    generation = d["kind"] == "generation"
    if generation != ("max_output_tokens" in d) or generation != ("context_tokens" in d):
        raise ManifestError(
            f"{source}: context_tokens and max_output_tokens belong to every generation model "
            "and to no other"
        )
    if generation == ("dimensions" in d):
        raise ManifestError(f"{source}: dimensions belong to every embedding model and to no other")
    if not d.get("fixture") and "retires_on" not in d and d["provider"] == "azure-openai":
        raise ManifestError(f"{source}: retires_on is missing; Microsoft publishes it")
    return Model(
        id=d["id"],
        family=d["family"],
        version=d["version"],
        provider=d["provider"],
        kind=d["kind"],
        tier=d["tier"],
        capabilities=frozenset(d["capabilities"]),
        tokenizer=d["tokenizer"],
        max_input_tokens=d["max_input_tokens"],
        context_tokens=d.get("context_tokens", d["max_input_tokens"]),
        max_output_tokens=d.get("max_output_tokens", 0),
        dimensions=d.get("dimensions"),
        retires_on=_day(source, d["retires_on"]) if "retires_on" in d else None,
        tools_without_reasoning_only=d.get("tools_without_reasoning_only", False),
        fixture=d.get("fixture", False),
    )


def _price(source: str, d: dict[str, Any], models: Mapping[str, Model]) -> Price:
    if d["model"] not in models:
        raise ManifestError(f"{source}: unknown model '{d['model']}'")
    starts = [t["above_input_tokens"] for t in d["tiers"]]
    if starts[0] != 0 or starts != sorted(set(starts)):
        raise ManifestError(f"{source}: tiers must start at 0 and rise")
    return Price(
        id=d["id"],
        version=d["version"],
        model=d["model"],
        processing=d["processing"],
        tiers=tuple(
            Rates(
                above_input_tokens=t["above_input_tokens"],
                input=t["input"],
                output=t["output"],
                # Without a price of its own, cached input costs what other input costs.
                cached_input=t.get("cached_input", t["input"]),
                cache_write=t.get("cache_write", t["input"]),
            )
            for t in d["tiers"]
        ),
        valid_until=_day(source, d["valid_until"]),
    )


def _deployment(
    source: str, d: dict[str, Any], models: Mapping[str, Model], prices: Mapping[str, Price]
) -> Deployment:
    model, price = models.get(d["model"]), prices.get(d["price"])
    if model is None:
        raise ManifestError(f"{source}: unknown model '{d['model']}'")
    if price is None:
        raise ManifestError(f"{source}: unknown price '{d['price']}'")
    if (price.model, price.processing) != (model.id, d["processing"]):
        raise ManifestError(f"{source}: the price is for another model or kind of processing")
    raw = cast(dict[str, Any] | None, d.get("evaluation"))
    if d["state"] == "approved" and raw is None:
        raise ManifestError(f"{source}: approved needs an evaluation")
    return Deployment(
        id=d["id"],
        state=d["state"],
        model=model,
        price=price,
        endpoint=d["endpoint"],
        provider_deployment=d["provider_deployment"],
        region=d["region"],
        processing=d["processing"],
        max_data_class=d["max_data_class"],
        purposes=frozenset(d["purposes"]),
        tokens_per_minute=d["quota"]["tokens_per_minute"],
        requests_per_minute=d["quota"].get("requests_per_minute"),
        evaluation=Evaluation(raw["status"], _day(source, raw["valid_until"]), raw.get("score"))
        if raw is not None
        else None,
    )


def _profile(
    source: str,
    d: dict[str, Any],
    deployments: Mapping[str, Deployment],
    callers: Mapping[str, Caller],
) -> Profile:
    for kind, known in (("candidates", deployments), ("callers", callers)):
        if missing := sorted(set(d[kind]) - known.keys()):
            raise ManifestError(f"{source}: unknown {kind} {missing}")
    chosen = [deployments[c] for c in d["candidates"]]
    requires = frozenset[str](d.get("requires", []))
    for c in chosen:
        if c.model.kind != d["kind"]:
            raise ManifestError(f"{source}: '{c.id}' is not for {d['kind']}")
        if lacking := sorted(requires - c.model.capabilities):
            raise ManifestError(f"{source}: '{c.id}' lacks {lacking}")
    output = d["limits"].get("max_output_tokens")
    if d["kind"] == "embedding":
        if "vector_space" not in d or output is not None or d["mode"] != "static":
            raise ManifestError(
                f"{source}: an embedding profile is static, names its vector_space and has no "
                "max_output_tokens"
            )
        if len({c.model.id for c in chosen}) != 1:
            raise ManifestError(f"{source}: one vector space needs one model")
    else:
        if output is None or "vector_space" in d:
            raise ManifestError(f"{source}: needs max_output_tokens, and has no vector_space")
        if small := [c.id for c in chosen if c.model.max_output_tokens < output]:
            raise ManifestError(f"{source}: max_output_tokens is above the limit of {small}")
    if (d["mode"] == "rules") != ("min_score" in d):
        raise ManifestError(f"{source}: min_score belongs to every profile with rules, no other")
    if d["mode"] == "cascade":
        tiers = [c.model.tier for c in chosen]
        if len(tiers) < 2 or tiers != sorted(set(tiers)):
            raise ManifestError(f"{source}: a cascade needs candidates of rising tier")
        if d["limits"]["max_attempts"] < 2:
            raise ManifestError(f"{source}: a cascade needs at least 2 attempts")
    return Profile(
        id=d["id"],
        version=d["version"],
        kind=d["kind"],
        mode=d["mode"],
        candidates=tuple(d["candidates"]),
        callers=frozenset(d["callers"]),
        budget_required=d["budget"] == "required",
        max_attempts=d["limits"]["max_attempts"],
        deadline_seconds=d["limits"]["deadline_seconds"],
        max_cost=d["limits"]["max_cost_micro_usd"],
        max_output_tokens=output,
        requires=requires,
        allow_downgrade=d.get("allow_downgrade", False),
        min_score=d.get("min_score"),
        attempt_seconds=d["limits"].get("attempt_seconds"),
        vector_space=d.get("vector_space"),
    )


def build_registry(docs: Documents, *, allow_fixtures: bool = False) -> ModelRegistry:
    """Parse and cross-check documents, from files or from the database."""
    _check("policy.yaml", docs.policy, POLICY_SCHEMA)
    unknown = docs.items.keys() - SCHEMAS.keys()
    if unknown:
        raise ManifestError(f"unknown kinds {sorted(unknown)}")
    for kind, schema in SCHEMAS.items():
        for name, doc in docs.items.get(kind, {}).items():
            _check(f"{kind}/{name}", doc, schema)

    def of(kind: str) -> Iterator[tuple[str, str, dict[str, Any]]]:
        for name, doc in docs.items.get(kind, {}).items():
            yield name, f"{kind}/{name}", doc

    models = {n: _model(s, d) for n, s, d in of("models")}
    if not allow_fixtures and (fake := sorted(m.id for m in models.values() if m.fixture)):
        raise ManifestError(f"fixtures are for tests and local runs only: {fake}")
    prices = {n: _price(s, d, models) for n, s, d in of("prices")}
    deployments = {n: _deployment(s, d, models, prices) for n, s, d in of("deployments")}
    callers = {
        n: Caller(
            id=n,
            client_id_env=d["client_id_env"],
            on_behalf_of=d["on_behalf_of"],
            data_class=d["data_class"],
            purposes=frozenset(d["purposes"]),
            requests_per_minute=d["limits"]["requests_per_minute"],
            concurrent=d["limits"]["concurrent"],
            holder=d.get("holder"),
        )
        for n, _, d in of("callers")
    }
    if len({c.client_id_env for c in callers.values()}) != len(callers):
        raise ManifestError("callers: two callers use the same client_id_env")
    profiles = {n: _profile(s, d, deployments, callers) for n, s, d in of("profiles")}
    return ModelRegistry(
        policy_version=docs.policy["version"],
        residency={c: frozenset(docs.policy["residency"][c]) for c in DATA_CLASSES},
        models=models,
        prices=prices,
        deployments=deployments,
        profiles=profiles,
        callers=callers,
    )


def load_registry(root: Path, *, allow_fixtures: bool = False) -> ModelRegistry:
    return build_registry(read_documents(root), allow_fixtures=allow_fixtures)
