"""Data loss prevention on message content: secrets and card numbers (SEC-005, ADR 0012).

Rules, matcher and actions are ported from MCP Gateway (``src/mcpgw/dataplane/dlp.py``, its
ADR 0014); keep the rules equal. The walk over A2A messages is this gateway's own.

A finding names the rule and the place, never the matched value, so audit events and errors
stay free of the data they protect (IDN-004).

- request: ``block`` (refuse the call before the agent sees it), ``log`` (audit only), ``off``;
- response: ``block`` (withhold it), ``redact`` (replace each match), ``log`` or ``off``.
"""

from __future__ import annotations

import bisect
import re
from collections.abc import Callable, Container, Iterable
from dataclasses import dataclass, field
from typing import Any, Literal, cast

from a2a.types import (
    Artifact,
    Message,
    Part,
    SendMessageRequest,
    Task,
    TaskArtifactUpdateEvent,
    TaskStatus,
    TaskStatusUpdateEvent,
)
from google.protobuf.struct_pb2 import Struct, Value

RequestAction = Literal["block", "log", "off"]
ResponseAction = Literal["block", "redact", "log", "off"]

# Findings kept in an audit event; the count is always exact.
MAX_REPORTED = 20
MAX_PATH = 200
# ``raw`` parts are scanned only when their media type says they are text.
_TEXT_MEDIA = re.compile(
    r"(?i)^(?:text/|application/(?:[\w.+-]*\+)?(?:json|xml|yaml|x-yaml|toml)\b)"
)

Spans = Callable[[str], list[tuple[int, int]]]


@dataclass(frozen=True, slots=True)
class Rule:
    """A regular expression, or a function returning (start, end) spans where a regular
    expression alone would be slow or imprecise."""

    id: str
    kind: Literal["secret", "pan"]
    pattern: re.Pattern[str] | None = None
    spans: Spans | None = None

    def find(self, text: str) -> list[tuple[int, int]]:
        if self.spans is not None:
            return self.spans(text)
        assert self.pattern is not None
        return [m.span() for m in self.pattern.finditer(text)]


@dataclass(frozen=True, slots=True)
class Finding:
    rule: str
    kind: str
    path: str


def _card_prefix(d: str) -> bool:
    """Issuer prefixes of the major networks, with their lengths (13-19 digits)."""
    n = len(d)
    two, four, six = int(d[:2]), int(d[:4]), int(d[:6])
    return (
        (d[0] == "4" and n in (13, 16, 19))  # Visa
        or (51 <= two <= 55 and n == 16)  # Mastercard
        or (222100 <= six <= 272099 and n == 16)  # Mastercard 2-series
        or (two in (34, 37) and n == 15)  # American Express
        or ((four == 6011 or two == 65 or 644 <= int(d[:3]) <= 649) and 16 <= n <= 19)  # Discover
        or (3528 <= four <= 3589 and 16 <= n <= 19)  # JCB
        or ((two in (36, 38, 39) or 300 <= int(d[:3]) <= 305) and 14 <= n <= 19)  # Diners
        or (two == 62 and 16 <= n <= 19)  # UnionPay
    )


# Runs of digits separated by at most one space or dash, not part of a longer number.
_DIGIT_RUN = re.compile(r"(?<!\d)\d+(?:[ -]\d+)*(?!\d)")
_GROUP = re.compile(r"\d+")
_DOUBLED = (0, 2, 4, 6, 8, 1, 3, 5, 7, 9)
# Card lengths by first digit, longest first (see _card_prefix); no network uses the others.
_LENGTHS = {
    "2": (16,),
    "3": (19, 18, 17, 16, 15, 14),
    "4": (19, 16, 13),
    "5": (16,),
    "6": (19, 18, 17, 16),
}


def _pan_spans(text: str) -> list[tuple[int, int]]:
    """Card numbers inside digit runs, written with or without single spaces or dashes. A run
    may hold more than the card ("4111 1111 1111 1111 0423"), so every window of whole groups
    is tried, longest first. Unlike the original in MCP Gateway, the Luhn sum of a window
    comes from prefix sums: a message full of single digits must not stall the gateway."""
    spans: list[tuple[int, int]] = []
    for run in _DIGIT_RUN.finditer(text):
        if run.end() - run.start() < 13:
            continue
        digits = ""
        begins: list[tuple[int, int]] = []  # (position in digits, position in text)
        ends: dict[int, int] = {}
        for g in _GROUP.finditer(text, run.start(), run.end()):
            begins.append((len(digits), g.start()))
            group = g.group()  # \d also matches other scripts' digits: read them as 0-9
            digits += group if group.isascii() else "".join(str(int(ch)) for ch in group)
            ends[len(digits)] = g.end()
        if len(digits) < 13:
            continue
        # sums[p][i]: Luhn sum of digits[:i], doubling the digits whose index has parity p.
        sums = ([0], [0])
        for i, ch in enumerate(digits):
            plain = ord(ch) - 48
            sums[i % 2].append(sums[i % 2][-1] + _DOUBLED[plain])
            sums[1 - i % 2].append(sums[1 - i % 2][-1] + plain)
        done = 0
        for first, start in begins:
            if first < done:
                continue
            for length in _LENGTHS.get(digits[first], ()):
                stop = first + length
                if stop not in ends:
                    continue
                luhn = sums[stop % 2]  # the last digit, at stop - 1, is not doubled
                if (luhn[stop] - luhn[first]) % 10:
                    continue
                window = digits[first:stop]
                if len(set(window)) > 1 and _card_prefix(window):
                    spans.append((start, ends[stop]))
                    done = stop
                    break
    return spans


_KEY_BEGIN = re.compile(r"-----BEGIN (?:[A-Z0-9]+ )*PRIVATE KEY-----")
_KEY_END = re.compile(r"-----END (?:[A-Z0-9]+ )*PRIVATE KEY-----")
MAX_KEY_BLOCK = 16384


def _key_spans(text: str) -> list[tuple[int, int]]:
    """A private key block from BEGIN to its END (or the BEGIN line alone if no END
    follows within MAX_KEY_BLOCK). One pass for each marker: linear in the text."""
    ends = [m.end() for m in _KEY_END.finditer(text)]
    spans: list[tuple[int, int]] = []
    covered = -1
    for m in _KEY_BEGIN.finditer(text):
        if m.start() < covered:
            continue
        i = bisect.bisect_left(ends, m.end())
        stop = ends[i] if i < len(ends) and ends[i] - m.end() <= MAX_KEY_BLOCK else m.end()
        spans.append((m.start(), stop))
        covered = stop
    return spans


RULES: tuple[Rule, ...] = (
    Rule("pan", "pan", spans=_pan_spans),
    Rule("private_key", "secret", spans=_key_spans),
    Rule("aws_access_key_id", "secret", re.compile(r"\b(?:AKIA|ASIA)[0-9A-Z]{16}\b")),
    Rule(
        "github_token", "secret", re.compile(r"\b(?:gh[pousr]_[A-Za-z0-9]{36}|github_pat_\w{22,})")
    ),
    Rule("slack_token", "secret", re.compile(r"\bxox[abprs]-[A-Za-z0-9-]{10,}")),
    Rule("google_api_key", "secret", re.compile(r"\bAIza[0-9A-Za-z_-]{35}")),
    Rule("stripe_secret_key", "secret", re.compile(r"\b[rs]k_live_[0-9A-Za-z]{16,}")),
    Rule("anthropic_api_key", "secret", re.compile(r"\bsk-ant-[A-Za-z0-9_-]{20,}")),
    Rule(
        "openai_api_key",
        "secret",
        re.compile(r"\bsk-(?:(?:proj|svcacct|admin)-[A-Za-z0-9_-]{20,}|[A-Za-z0-9]{48}\b)"),
    ),
    Rule("grafana_token", "secret", re.compile(r"\b(?:glc|glsa)_[A-Za-z0-9+/=_-]{32,}")),
    Rule(
        "jwt",
        "secret",
        re.compile(r"\beyJ[A-Za-z0-9_-]{8,}\.eyJ[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{16,}"),
    ),
    Rule("azure_storage_key", "secret", re.compile(r"AccountKey=[A-Za-z0-9+/]{86}==")),
    Rule("azure_sas_signature", "secret", re.compile(r"[?&]sig=[A-Za-z0-9%+/=]{30,}")),
    Rule(
        "connection_string_password",
        "secret",
        re.compile(r"(?i)(?<![A-Za-z])(?:password|pwd)=[^;\s'\"<>{}]{6,}"),
    ),
)
RULE_IDS = frozenset(r.id for r in RULES)


def _matches(text: str) -> list[tuple[int, int, Rule]]:
    """Non-overlapping matches, earliest first; at one position the first rule wins."""
    found = [(start, stop, rule) for rule in RULES for start, stop in rule.find(text)]
    found.sort(key=lambda f: (f[0], -f[1]))
    out: list[tuple[int, int, Rule]] = []
    end = -1
    for start, stop, rule in found:
        if start >= end:
            out.append((start, stop, rule))
            end = stop
    return out


@dataclass(slots=True)
class Scan:
    findings: list[Finding] = field(default_factory=list[Finding])

    @property
    def count(self) -> int:
        return len(self.findings)

    @property
    def rules(self) -> list[str]:
        return sorted({f.rule for f in self.findings})

    @property
    def kinds(self) -> list[str]:
        return sorted({f.kind for f in self.findings})

    def add(self, other: Scan) -> None:
        self.findings += other.findings

    def report(self, action: str) -> dict[str, Any]:
        """Audit detail: rules and places, never values."""
        return {
            "action": action,
            "count": self.count,
            "rules": self.rules,
            "findings": [{"rule": f.rule, "path": f.path} for f in self.findings[:MAX_REPORTED]],
        }


@dataclass(frozen=True, slots=True)
class DlpActions:
    """Actions for one agent: the deployment's defaults, or what its manifest says."""

    request: RequestAction = "block"
    response: ResponseAction = "redact"


@dataclass(slots=True)
class _Walker:
    """Scans the content fields of A2A messages; with ``redact`` it rewrites them in place.
    IDs, enum values and extension URIs are protocol fields, not content."""

    redact: bool
    scan: Scan = field(default_factory=Scan)

    def text(self, value: str, path: str) -> str:
        hits = _matches(value)
        if not hits:
            return value
        self.scan.findings += [Finding(r.id, r.kind, path[:MAX_PATH]) for _, _, r in hits]
        if not self.redact:
            return value
        parts: list[str] = []
        pos = 0
        for start, stop, rule in hits:
            parts += [value[pos:start], f"[REDACTED:{rule.id}]"]
            pos = stop
        parts.append(value[pos:])
        return "".join(parts)

    def json(self, value: Any, path: str) -> Any:
        if isinstance(value, str):
            return self.text(value, path)
        if isinstance(value, dict):
            items = cast(dict[str, Any], value).items()
            return {k: self.json(v, f"{path}/{_key(k)}") for k, v in items}
        if isinstance(value, list):
            return [self.json(v, f"{path}/{i}") for i, v in enumerate(cast(list[Any], value))]
        return value

    def value(self, value: Value, path: str) -> None:
        kind = value.WhichOneof("kind")
        if kind == "string_value":
            new = self.text(value.string_value, path)
            if new != value.string_value:
                value.string_value = new
        elif kind == "struct_value":
            self.struct(value.struct_value, path)
        elif kind == "list_value":
            for i, item in enumerate(value.list_value.values):
                self.value(item, f"{path}/{i}")

    def struct(self, struct: Struct, path: str, skip: Container[str] = ()) -> None:
        for key in struct.fields:
            if key not in skip:
                self.value(struct.fields[key], f"{path}/{_key(key)}")

    def field(self, owner: Any, name: str, path: str) -> None:
        old = getattr(owner, name)
        if old:
            new = self.text(old, f"{path}/{name}")
            if new != old:
                setattr(owner, name, new)

    def parts(self, parts: Iterable[Part], path: str) -> None:
        for i, part in enumerate(parts):
            here = f"{path}/parts/{i}"
            kind = part.WhichOneof("content")
            if kind in ("text", "url"):
                self.field(part, kind, here)
            elif kind == "data":
                self.value(part.data, f"{here}/data")
            elif kind == "raw" and _TEXT_MEDIA.match(part.media_type):
                old = part.raw.decode("utf-8", errors="replace")
                new = self.text(old, f"{here}/raw")
                if new != old:
                    part.raw = new.encode()
            self.field(part, "filename", here)
            self.struct(part.metadata, f"{here}/metadata")

    def message(self, message: Message, path: str, skip: Container[str] = ()) -> None:
        self.parts(message.parts, path)
        self.struct(message.metadata, f"{path}/metadata", skip)

    def artifact(self, artifact: Artifact, path: str) -> None:
        self.field(artifact, "name", path)
        self.field(artifact, "description", path)
        self.parts(artifact.parts, path)
        self.struct(artifact.metadata, f"{path}/metadata")

    def status(self, status: TaskStatus, path: str) -> None:
        if status.HasField("message"):
            self.message(status.message, f"{path}/message")


def _key(key: str) -> str:
    """A JSON object key in a path. Keys come from the message, so one that looks like the
    data the rules protect is not written out."""
    return "[key]" if _matches(key) else key.replace("~", "~0").replace("/", "~1")


def scan_request(params: SendMessageRequest, skip_metadata: Container[str] = ()) -> Scan:
    walker = _Walker(redact=False)
    walker.message(params.message, "/message", skip_metadata)
    walker.struct(params.metadata, "/metadata")
    return walker.scan


Response = Task | Message | TaskStatusUpdateEvent | TaskArtifactUpdateEvent


def scan_response(event: Response, *, redact: bool) -> Scan:
    walker = _Walker(redact=redact)
    if isinstance(event, Message):
        walker.message(event, "/message")
        return walker.scan
    if isinstance(event, Task):
        walker.status(event.status, "/status")
        for i, artifact in enumerate(event.artifacts):
            walker.artifact(artifact, f"/artifacts/{i}")
        for i, message in enumerate(event.history):
            walker.message(message, f"/history/{i}")
    elif isinstance(event, TaskStatusUpdateEvent):
        walker.status(event.status, "/status")
    else:
        walker.artifact(event.artifact, "/artifact")
    walker.struct(event.metadata, "/metadata")
    return walker.scan


def redact_json(value: Any, path: str) -> tuple[Any, Scan]:
    """A redacted copy of plain JSON (the message and data of an agent's error)."""
    walker = _Walker(redact=True)
    return walker.json(value, path), walker.scan
