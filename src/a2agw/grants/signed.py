"""Signed records: one envelope for approvals, child grants, decisions and receipts (ADR 0009).

A record is plain JSON, readable without decoding::

    {"type": "a2agw.approval/1", "iss": "...", "kid": "...", "payload": {...}, "sig": "..."}

``sig`` is Ed25519 over ``a2agw.signed/1\\n`` plus the canonical JSON of the other fields, so
``type`` is signed too and a record of one kind can never pass as another. Payloads hold no
floating-point numbers (money is in minor units), which keeps the canonical form unambiguous.

:class:`Trust` maps ``role -> issuer -> public keys``. A role says what an issuer may sign:
only an ``approval-issuer`` signs approvals, only the ``gateway`` signs handoffs.
"""

from __future__ import annotations

import base64
import binascii
import hashlib
import json
from collections.abc import Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Literal, cast

from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey, Ed25519PublicKey

from a2agw.audit.events import canonical_json

Role = Literal["approval-issuer", "agent", "gateway", "billing"]
ROLES: tuple[Role, ...] = ("approval-issuer", "agent", "gateway", "billing")

_DOMAIN = "a2agw.signed/1\n"
_FIELDS = frozenset({"type", "iss", "kid", "payload", "sig"})

Record = dict[str, Any]


class RecordError(ValueError):
    """``code``: ``malformed``, ``wrong_type``, ``untrusted_issuer`` or ``bad_signature``."""

    def __init__(self, code: str) -> None:
        super().__init__(code)
        self.code = code


def _b64(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).decode().rstrip("=")


def _unb64(text: str) -> bytes:
    return base64.urlsafe_b64decode(text + "=" * (-len(text) % 4))


def _no_floats(value: Any) -> bool:
    if isinstance(value, float):
        return False
    if isinstance(value, dict):
        return all(_no_floats(v) for v in cast(dict[str, Any], value).values())
    if isinstance(value, list):
        return all(_no_floats(v) for v in cast(list[Any], value))
    return True


def _message(record: Mapping[str, Any]) -> bytes:
    signed = {k: record[k] for k in ("type", "iss", "kid", "payload")}
    return (_DOMAIN + canonical_json(signed)).encode()


def digest(value: Any) -> str:
    """SHA-256 of the canonical JSON: the reference to a record, safe to log."""
    return hashlib.sha256(canonical_json(value).encode()).hexdigest()


def _unique(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    out = dict(pairs)
    if len(out) != len(pairs):
        raise RecordError("malformed")
    return out


def strict_loads(text: str) -> Any:
    """JSON without duplicate keys: two parsers must never read one record differently."""
    try:
        return json.loads(text, object_pairs_hook=_unique)
    except (ValueError, RecursionError):
        raise RecordError("malformed") from None


def public_text(key: Ed25519PublicKey) -> str:
    return _b64(key.public_bytes(serialization.Encoding.Raw, serialization.PublicFormat.Raw))


def key_id(key: Ed25519PublicKey) -> str:
    return hashlib.sha256(public_text(key).encode()).hexdigest()[:16]


@dataclass(frozen=True, slots=True)
class Signer:
    issuer: str
    signing: Ed25519PrivateKey = field(repr=False)

    @classmethod
    def generate(cls, issuer: str) -> Signer:
        return cls(issuer, Ed25519PrivateKey.generate())

    @classmethod
    def from_pem(cls, issuer: str, path: Path) -> Signer:
        key = serialization.load_pem_private_key(path.read_bytes(), password=None)
        if not isinstance(key, Ed25519PrivateKey):
            raise ValueError(f"{path.name}: not an Ed25519 private key")
        return cls(issuer, key)

    def write_pem(self, path: Path) -> None:
        path.write_bytes(
            self.signing.private_bytes(
                serialization.Encoding.PEM,
                serialization.PrivateFormat.PKCS8,
                serialization.NoEncryption(),
            )
        )

    def sign(self, type_: str, payload: dict[str, Any]) -> Record:
        if not _no_floats(payload):
            raise ValueError("signed payloads hold no floating-point numbers")
        record: Record = {
            "type": type_,
            "iss": self.issuer,
            "kid": key_id(self.signing.public_key()),
            "payload": payload,
        }
        record["sig"] = _b64(self.signing.sign(_message(record)))
        return record


class Trust:
    """Public keys a verifier trusts, by role. Each component has its own."""

    def __init__(self) -> None:
        self._keys: dict[tuple[str, str, str], Ed25519PublicKey] = {}

    def add(self, role: Role, issuer: str, key: Ed25519PublicKey) -> Trust:
        self._keys[(role, issuer, key_id(key))] = key
        return self

    def add_signer(self, role: Role, signer: Signer) -> Trust:
        return self.add(role, signer.issuer, signer.signing.public_key())

    @classmethod
    def from_doc(cls, doc: Any) -> Trust:
        """``{role: {issuer: [public key, ...]}}``; several keys allow rotation."""
        trust = cls()
        if not isinstance(doc, dict):
            raise ValueError("trust file: not an object")
        for role, issuers in cast(dict[str, Any], doc).items():
            if role not in ROLES or not isinstance(issuers, dict):
                raise ValueError(f"trust file: unknown role '{role}'")
            for issuer, keys in cast(dict[str, Any], issuers).items():
                for text in cast(list[str], keys):
                    try:
                        key = Ed25519PublicKey.from_public_bytes(_unb64(text))
                    except (ValueError, TypeError, binascii.Error):
                        raise ValueError(f"trust file: bad key for '{issuer}'") from None
                    trust.add(role, issuer, key)
        return trust

    @classmethod
    def from_file(cls, path: Path) -> Trust:
        return cls.from_doc(json.loads(path.read_text(encoding="utf-8")))

    def to_doc(self) -> dict[str, dict[str, list[str]]]:
        doc: dict[str, dict[str, list[str]]] = {}
        for (role, issuer, _), key in sorted(self._keys.items(), key=lambda i: i[0]):
            doc.setdefault(role, {}).setdefault(issuer, []).append(public_text(key))
        return doc

    def verify(self, record: Any, *, type_: str, role: Role) -> tuple[str, dict[str, Any]]:
        """``(issuer, payload)`` of a valid record, else :class:`RecordError`."""
        if not isinstance(record, dict):
            raise RecordError("malformed")
        r = cast(dict[str, Any], record)
        if set(r) != _FIELDS or not all(isinstance(r[k], str) for k in _FIELDS - {"payload"}):
            raise RecordError("malformed")
        if not isinstance(r["payload"], dict) or not _no_floats(r["payload"]):
            raise RecordError("malformed")
        if r["type"] != type_:
            raise RecordError("wrong_type")
        key = self._keys.get((role, r["iss"], r["kid"]))
        if key is None:
            raise RecordError("untrusted_issuer")
        try:
            key.verify(_unb64(r["sig"]), _message(r))
        except (InvalidSignature, ValueError):
            raise RecordError("bad_signature") from None
        return r["iss"], cast(dict[str, Any], r["payload"])
