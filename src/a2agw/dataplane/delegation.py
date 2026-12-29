"""Delegation chain (DLG-001, ADR 0003).

When an agent behind the gateway calls another agent through the gateway, the gateway must
know the call belongs to an earlier one. It sends every downstream call an
``A2A-Gateway-Chain`` header that the agent passes back on its own calls through the
gateway, as it would pass ``traceparent``. The value is signed by the gateway (HMAC-SHA256)
and carries:

- ``r``: the root ID, minted when a call arrives without a chain;
- ``p``: the aliases on the path so far; the last one is the **holder**, the agent the
  value was sent to;
- ``e``: when the chain expires (epoch seconds), set once at the root.

On the way in, the gateway checks the signature and expiry, that the caller is the holder
(its caller manifest names the agent it runs, ``agent:``), that the target is not already
on the path (loop) and that the path stays within the depth limit. A caller that is a
registered agent and sends no chain starts a new one with itself as the first hop, so a
call back to it is a loop too.

An agent that drops the header starts a new root: the gateway cannot force propagation.
The per-caller limits (M3c) still apply to it.
"""

from __future__ import annotations

import base64
import binascii
import hashlib
import hmac
import json
import logging
import secrets
import time
import uuid
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from typing import Any, Literal

log = logging.getLogger(__name__)

HEADER = "A2A-Gateway-Chain"
_VERSION = "v1"
MIN_KEY_BYTES = 32

RejectCode = Literal["invalid_delegation_chain", "delegation_loop", "delegation_depth_exceeded"]


@dataclass(frozen=True, slots=True)
class Chain:
    root: str
    path: tuple[str, ...]
    expires: float

    @property
    def holder(self) -> str | None:
        return self.path[-1] if self.path else None

    @property
    def depth(self) -> int:
        """Hops so far: the number of aliases on the path."""
        return len(self.path)


@dataclass(frozen=True, slots=True)
class Rejection:
    code: RejectCode
    reason: str
    """Audit detail: ``bad_signature``, ``expired``, ``holder_mismatch``, ``loop``, ..."""
    status: int


def _b64(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).decode().rstrip("=")


def _unb64(text: str) -> bytes:
    return base64.urlsafe_b64decode(text + "=" * (-len(text) % 4))


class ChainSigner:
    """Signs and verifies chain values. The first key signs; every key verifies, so a key
    can be rotated by adding the new one first and removing the old one later."""

    def __init__(
        self,
        keys: Sequence[str],
        *,
        ttl_seconds: float = 3600.0,
        clock: Callable[[], float] = time.time,
    ) -> None:
        encoded = [k.encode() for k in keys if k]
        if not encoded:
            log.warning(
                "A2AGW_CHAIN_KEYS is not set: delegation chains use a random per-process key "
                "and do not survive a restart or cross replicas"
            )
            encoded = [secrets.token_bytes(MIN_KEY_BYTES)]
        if any(len(k) < MIN_KEY_BYTES for k in encoded):
            raise ValueError(f"every delegation chain key needs at least {MIN_KEY_BYTES} bytes")
        self._keys = encoded
        self._ttl = ttl_seconds
        self._clock = clock

    def _sign(self, key: bytes, body: str) -> str:
        return _b64(hmac.new(key, f"{_VERSION}.{body}".encode(), hashlib.sha256).digest())

    def encode(self, chain: Chain) -> str:
        payload = {"r": chain.root, "p": list(chain.path), "e": int(chain.expires)}
        body = _b64(json.dumps(payload, separators=(",", ":"), sort_keys=True).encode())
        return f"{_VERSION}.{body}.{self._sign(self._keys[0], body)}"

    def decode(self, value: str) -> Chain | Rejection:
        version, _, rest = value.strip().partition(".")
        body, _, signature = rest.partition(".")
        if version != _VERSION or not body or not signature:
            return _invalid("malformed")
        if not any(hmac.compare_digest(self._sign(k, body), signature) for k in self._keys):
            return _invalid("bad_signature")
        try:
            payload: Any = json.loads(_unb64(body))
            root, path, expires = payload["r"], payload["p"], payload["e"]
        except (binascii.Error, ValueError, KeyError, TypeError):
            return _invalid("malformed")
        if (
            not isinstance(root, str)
            or not isinstance(path, list)
            or not all(isinstance(a, str) for a in path)  # pyright: ignore[reportUnknownVariableType]
            or not isinstance(expires, int)
        ):
            return _invalid("malformed")
        if expires <= self._clock():
            return _invalid("expired")
        return Chain(root=root, path=tuple(path), expires=float(expires))  # pyright: ignore[reportUnknownArgumentType]

    def new_root(self, first_hop: str | None) -> Chain:
        return Chain(
            root=uuid.uuid4().hex,
            path=(first_hop,) if first_hop else (),
            expires=self._clock() + self._ttl,
        )


def _invalid(reason: str) -> Rejection:
    return Rejection("invalid_delegation_chain", reason, 400)


def extend(
    signer: ChainSigner,
    header: str | None,
    *,
    caller_agent: str | None,
    target: str,
    max_depth: int,
    start: Chain | None = None,
) -> Chain | Rejection:
    """The chain for a call to ``target``, or why the call is refused.

    ``caller_agent`` is the alias the authenticated caller runs (its manifest's ``agent``),
    None for users and for callers that are not agents. ``start`` replaces the new root of a call
    that belongs to an authorized task (ADR 0016).
    """
    if header is None:
        inbound = start or signer.new_root(caller_agent)
    else:
        decoded = signer.decode(header)
        if isinstance(decoded, Rejection):
            return decoded
        if caller_agent is None or decoded.holder != caller_agent:
            return _invalid("holder_mismatch")
        inbound = decoded
    if target in inbound.path:
        return Rejection("delegation_loop", "loop", 403)
    if inbound.depth + 1 > max_depth:
        return Rejection("delegation_depth_exceeded", "depth", 403)
    return Chain(root=inbound.root, path=(*inbound.path, target), expires=inbound.expires)
