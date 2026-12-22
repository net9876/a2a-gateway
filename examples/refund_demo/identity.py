"""Test sign-in for people, and the test approval issuer. Fixtures, never a real identity.

People and agents are separate: an approver, a reviewer and an auditor each prove who they are
with a token of the test identity provider. An agent has no such token, so nothing an agent
says about "the human who approved this" is ever used.
"""

from __future__ import annotations

import time
from dataclasses import dataclass, field
from typing import Any

import jwt
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from a2agw.grants.model import Operation, issue_approval
from a2agw.grants.signed import Record, Signer
from refund_demo.trace import ISSUER, SERVICE, TraceEvent, TraceStore

IDP = "https://people.demo.invalid"
AUDIENCE = "refund-demo"

APPROVER = "refund-approver"
REVIEWER = "refund-reviewer"
AUDITOR = "auditor"


class SignInError(Exception):
    pass


@dataclass(frozen=True, slots=True)
class Person:
    subject: str
    roles: frozenset[str]


@dataclass(slots=True)
class TestIdp:
    __test__ = False  # not a pytest class

    signing: Ed25519PrivateKey = field(default_factory=Ed25519PrivateKey.generate, repr=False)

    def token(self, subject: str, *roles: str, ttl: int = 600) -> str:
        now = int(time.time())
        claims = {
            "iss": IDP,
            "aud": AUDIENCE,
            "sub": subject,
            "roles": list(roles),
            "iat": now,
            "exp": now + ttl,
        }
        return jwt.encode(claims, self.signing, algorithm="EdDSA")

    def person(self, token: str | None, role: str) -> Person:
        """The signed-in person, if the token is valid and grants ``role``."""
        try:
            claims: dict[str, Any] = jwt.decode(
                token or "",
                self.signing.public_key(),
                algorithms=["EdDSA"],
                audience=AUDIENCE,
                issuer=IDP,
                options={"require": ["exp", "iat", "sub"]},
            )
        except jwt.PyJWTError:
            raise SignInError("not signed in") from None
        roles = frozenset(str(r) for r in claims.get("roles", []))
        if role not in roles:
            raise SignInError(f"role {role} is required")
        return Person(str(claims["sub"]), roles)


@dataclass(slots=True)
class ApprovalIssuer:
    """Signs an approval only for a person who signed in with the approver role."""

    idp: TestIdp
    signer: Signer
    store: TraceStore

    def approve(
        self,
        token: str | None,
        operation: Operation,
        *,
        limit_minor: int,
        delegate: str,
        chain_root: str,
        trace_id: str,
        ttl_seconds: int = 900,
        max_redelegations: int = 1,
    ) -> Record:
        person = self.idp.person(token, APPROVER)
        record = issue_approval(
            self.signer,
            operation,
            approver=person.subject,
            limit_minor=limit_minor,
            audience=SERVICE,
            delegate=delegate,
            chain_root=chain_root,
            ttl_seconds=ttl_seconds,
            max_redelegations=max_redelegations,
        )
        self.store.add(
            TraceEvent(
                trace_id=trace_id,
                component=ISSUER,
                event="approval.issued",
                actor=person.subject,
                target=delegate,
                chain_root=chain_root,
                approval_id=record["payload"]["approval_id"],
                payment_id=operation.payment_id,
                limit_minor=limit_minor,
                currency=operation.currency,
            )
        )
        return record
