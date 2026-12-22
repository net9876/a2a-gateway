"""Agent Card signatures (REG-008): JWS over the canonical card, A2A 1.0 section 8.4.

The keys come only from the manifest, so they are approved like the pin. A ``jku`` in the
signature header is ignored: a card must not choose the key it is checked with. The pin
(REG-003) stays required; the signature adds that the agent's owner made this card.
"""

from __future__ import annotations

import json
from collections.abc import Sequence
from dataclasses import dataclass, field
from typing import cast

from a2a.types import AgentCard
from a2a.utils.signing import (
    NoSignatureError,
    SignatureVerificationError,
    create_signature_verifier,
)
from cryptography.hazmat.primitives.asymmetric.rsa import RSAPublicKey
from jwt import InvalidKeyError, PyJWK
from jwt.exceptions import PyJWTError

ALGORITHMS = ("ES256", "ES384", "ES512", "EdDSA", "RS256", "RS384", "RS512", "PS256")
MIN_RSA_BITS = 2048


class CardKeyError(ValueError):
    pass


class SignatureRejected(Exception):
    """``code``: ``signature_missing`` or ``signature_invalid``."""

    def __init__(self, code: str) -> None:
        super().__init__(code)
        self.code = code


@dataclass(frozen=True, slots=True)
class CardKey:
    kid: str
    jwk: str
    """The public key as JSON text: comparable, so a changed key re-resolves the agent."""
    key: PyJWK = field(compare=False, repr=False)

    @classmethod
    def parse(cls, text: str) -> CardKey:
        data = cast(dict[str, str], json.loads(text))
        kid = data["kid"]
        try:
            key = PyJWK(data)
        except (PyJWTError, ValueError, KeyError):
            raise CardKeyError(f"key '{kid}' is not a usable public key") from None
        if key.algorithm_name not in ALGORITHMS:
            raise CardKeyError(f"key '{kid}': algorithm {key.algorithm_name} is not allowed")
        if isinstance(key.key, RSAPublicKey) and key.key.key_size < MIN_RSA_BITS:
            raise CardKeyError(f"key '{kid}': RSA keys need at least {MIN_RSA_BITS} bits")
        return cls(kid=kid, jwk=json.dumps(data, sort_keys=True), key=key)


def verify_card(card: AgentCard, keys: Sequence[CardKey]) -> str | None:
    """The ``kid`` of a pinned key that signed ``card``, or :class:`SignatureRejected`.
    Without pinned keys nothing is checked and the answer is None."""
    if not keys:
        return None
    code = "signature_missing"
    for pinned in keys:

        def provide(kid: str | None, _jku: str | None, pinned: CardKey = pinned) -> PyJWK:
            if kid != pinned.kid:
                raise InvalidKeyError("not this key")
            return pinned.key

        # One verifier per key, limited to that key's own algorithm (no algorithm confusion).
        verify = create_signature_verifier(provide, [pinned.key.algorithm_name])
        try:
            verify(card)
        except NoSignatureError:
            break
        except SignatureVerificationError:
            code = "signature_invalid"
            continue
        return pinned.kid
    raise SignatureRejected(code)
