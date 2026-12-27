"""One Agent Card check, shared by calls, registration and background revalidation.

Fetch from the manifest's ``card_url``, pin (REG-003), parse, signature (REG-008). The answer
separates what the agent *said* from whether it could be reached: ``rejected`` is a complete
answer that is not the approved card, ``unavailable`` is no usable answer (scaled to zero,
timeout, 5xx) and says nothing about the card (REG-009).
"""

from __future__ import annotations

import hashlib
import json
import re
from dataclasses import dataclass
from typing import Any, Literal, cast
from urllib.parse import urlsplit

import anyio
import httpx
from a2a.client.card_resolver import parse_agent_card
from a2a.types import AgentCard

from a2agw.registry.cards import CardError, card_pin, downstream_card
from a2agw.registry.manifests import AgentManifest, CardEntry, CardSkill
from a2agw.registry.signatures import SignatureRejected, verify_card

MAX_CARD_BYTES = 512 * 1024
_DIFF_ITEMS = 50

Outcome = Literal["verified", "rejected", "unavailable"]


@dataclass(frozen=True, slots=True)
class CardCheck:
    outcome: Outcome
    reason: str = ""
    """``pin_mismatch``, ``signature_missing``, ``signature_invalid``, ``card_invalid``;
    ``card_unavailable`` or ``credential_missing`` when there was no answer to judge."""
    detail: str = ""
    """For ``unavailable``: ``timeout``, ``connect``, ``http_503``, ... Never a URL."""
    pin: str | None = None
    card_json: dict[str, Any] | None = None
    """The card as served. Only set when it has a pin, so it is known to be storable."""
    card: AgentCard | None = None
    kid: str | None = None
    """Key that signed the card, when the manifest names keys."""


def card_binding(manifest: AgentManifest) -> str:
    """Hash of everything in a manifest that decides whether a card is the approved one. A
    check result belongs to the manifest it was made for: another binding, another result."""
    doc = {
        "alias": manifest.alias,
        "endpoint": manifest.endpoint,
        "card_url": manifest.card_url,
        "card_sha256": manifest.card_sha256,
        "card_keys": [k.jwk for k in manifest.card_keys],
    }
    return hashlib.sha256(json.dumps(doc, sort_keys=True).encode()).hexdigest()


def _has_nul(value: Any) -> bool:
    """PostgreSQL cannot store U+0000 in JSONB; no honest card has one."""
    if isinstance(value, str):
        return "\x00" in value
    if isinstance(value, dict):
        items = cast(dict[str, Any], value).items()
        return any(_has_nul(k) or _has_nul(v) for k, v in items)
    if isinstance(value, list):
        return any(_has_nul(v) for v in cast(list[Any], value))
    return False


async def _fetch(http: httpx.AsyncClient, url: str) -> bytes | None:
    """The body, or None if it is larger than any card should be."""
    async with http.stream("GET", url) as resp:
        resp.raise_for_status()
        body = bytearray()
        async for chunk in resp.aiter_bytes():
            body += chunk
            if len(body) > MAX_CARD_BYTES:
                return None
    return bytes(body)


async def check_card(
    manifest: AgentManifest, http: httpx.AsyncClient, *, deadline: float | None = None
) -> CardCheck:
    """Fetch and judge the card. ``deadline`` (seconds) bounds the whole fetch, body included."""
    try:
        with anyio.fail_after(deadline):
            body = await _fetch(http, manifest.card_url)
    except (TimeoutError, httpx.TimeoutException):
        return CardCheck("unavailable", "card_unavailable", "timeout")
    except httpx.HTTPStatusError as e:
        return CardCheck("unavailable", "card_unavailable", f"http_{e.response.status_code}")
    except httpx.HTTPError:
        return CardCheck("unavailable", "card_unavailable", "connect")
    if body is None:
        return CardCheck("rejected", "card_invalid")
    try:
        data = json.loads(body)
    except RecursionError:
        return CardCheck("rejected", "card_invalid")
    except ValueError:
        # An error page of a proxy in front of the agent, for example.
        return CardCheck("unavailable", "card_unavailable", "not_json")
    return judge_card(manifest, data)


def judge_card(manifest: AgentManifest, data: Any) -> CardCheck:
    invalid = CardCheck("rejected", "card_invalid")
    if not isinstance(data, dict):
        return invalid
    card_json = cast(dict[str, Any], data)
    try:
        pin = card_pin(card_json)
        json.dumps(card_json, ensure_ascii=False).encode()  # signatures too: no lone surrogates
        if _has_nul(card_json):
            return invalid
    except (CardError, UnicodeError, RecursionError):
        return invalid

    def rejected(reason: str) -> CardCheck:
        return CardCheck("rejected", reason, pin=pin, card_json=card_json)

    if pin != manifest.card_sha256:  # "unpinned" never matches
        return rejected("pin_mismatch")
    try:
        card = parse_agent_card(dict(card_json))
        downstream_card(card, manifest.endpoint)  # offers a binding the gateway can call
    except Exception:
        return rejected("card_invalid")
    # Checked on every fetch: the pin leaves ``signatures`` out, so it does not see a
    # signature that was removed or replaced (REG-008).
    try:
        kid = verify_card(card, manifest.card_keys)
    except SignatureRejected as e:
        return rejected(e.code)
    return CardCheck("verified", pin=pin, card_json=card_json, card=card, kid=kid)


_URL = re.compile(r"https?://[^\s<>\"')\]]+", re.IGNORECASE)


def card_entry(manifest: AgentManifest, card: AgentCard) -> CardEntry:
    """What ``GET /agents`` shows of a verified card (REG-005). URLs on the agent's own host
    are taken out of the texts: the downstream address never appears (SEC-002)."""
    hosts = {urlsplit(manifest.endpoint).hostname}
    for interface in card.supported_interfaces:
        try:
            hosts.add(urlsplit(interface.url).hostname)
        except ValueError:
            continue

    def hide(match: re.Match[str]) -> str:
        try:
            internal = urlsplit(match.group()).hostname in hosts
        except ValueError:
            internal = True
        return "[internal address]" if internal else match.group()

    def clean(text: str) -> str:
        return _URL.sub(hide, text)

    return CardEntry(
        status="verified",
        description=clean(card.description),
        skills=tuple(
            CardSkill(
                id=clean(s.id),
                name=clean(s.name),
                description=clean(s.description),
                tags=tuple(clean(t) for t in s.tags),
            )
            for s in card.skills
        ),
    )


def card_changes(approved: dict[str, Any] | None, candidate: dict[str, Any]) -> dict[str, Any]:
    """What a reviewer looks at first: names of changed fields and skill IDs, no values."""
    before = approved or {}

    def skills(card: dict[str, Any]) -> dict[str, Any]:
        found = card.get("skills")
        if not isinstance(found, list):
            return {}
        items = [cast(dict[str, Any], s) for s in cast(list[Any], found) if isinstance(s, dict)]
        return {str(s.get("id"))[:128]: s for s in items}

    old, new = skills(before), skills(candidate)
    fields = [k for k in sorted({*before, *candidate}) if before.get(k) != candidate.get(k)]
    return {
        "fields": [f[:128] for f in fields][:_DIFF_ITEMS],
        "skills_added": sorted(new.keys() - old.keys())[:_DIFF_ITEMS],
        "skills_removed": sorted(old.keys() - new.keys())[:_DIFF_ITEMS],
        "skills_changed": sorted(k for k in old.keys() & new.keys() if old[k] != new[k])[
            :_DIFF_ITEMS
        ],
    }
