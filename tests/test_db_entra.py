"""Entra-token sign-in to Azure PostgreSQL (M4)."""

from __future__ import annotations

from typing import Any

import pytest

from a2agw.store.db import PG_ENTRA_SCOPE, entra_password, make_engine


class FakeCredential:
    def __init__(self) -> None:
        self.scopes: list[str] = []

    def get_token(self, scope: str) -> Any:
        self.scopes.append(scope)

        class Token:
            token = f"tok-{len(self.scopes)}"

        return Token()


async def test_a_fresh_token_per_connection() -> None:
    cred = FakeCredential()
    password = entra_password(credential=cred)
    assert await password() == "tok-1"
    assert await password() == "tok-2"
    assert cred.scopes == [PG_ENTRA_SCOPE, PG_ENTRA_SCOPE]


def test_entra_needs_postgresql() -> None:
    with pytest.raises(ValueError, match="postgresql"):
        make_engine("sqlite+aiosqlite:///x.db", entra_auth=True)
