"""GET /auth/bankid-identity (api.auth.bankid_identity): the settings BankID row's read of the caller's own
bankid_identities row, Accounted's browser read under the `auth.uid() = user_id` select policy."""

from collections.abc import AsyncIterator
from datetime import UTC, datetime
from uuid import UUID

import httpx
import pytest
import pytest_asyncio
from api.auth.identity import InMemoryIdentityProvider
from api.common.route_context import request_user
from api.models.user import User
from fastapi import FastAPI
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio

AS_OTHER = {"X-Test-User": "other"}
LINKED_AT = datetime(2026, 3, 4, 5, 6, 7, tzinfo=UTC)


@pytest_asyncio.fixture
async def anon(app: FastAPI) -> AsyncIterator[None]:
  previous = app.dependency_overrides[request_user]
  app.dependency_overrides[request_user] = lambda: None
  yield
  app.dependency_overrides[request_user] = previous


@pytest.fixture(autouse=True)
def _provider(idp: InMemoryIdentityProvider, hosted: pytest.MonkeyPatch) -> None:
  """Every user here is factor-less, so require_auth lets the AAL1 session through."""


async def link(session: AsyncSession, user_id: UUID, given_name: str | None, surname: str | None) -> None:
  await session.execute(
    text(
      "INSERT INTO bankid_identities (user_id, personal_number_hash, personal_number_enc, given_name, surname, linked_at) "
      "VALUES (:u, :h, '\\x01', :g, :s, :l)"
    ),
    {"u": user_id, "h": f"hash-{user_id}", "g": given_name, "s": surname, "l": LINKED_AT},
  )


class TestOwnBankidIdentity:
  async def test_returns_401_when_unauthenticated(self, client: httpx.AsyncClient, anon: None) -> None:
    assert (await client.get("/auth/bankid-identity")).status_code == 401

  async def test_returns_null_without_a_linked_identity(self, client: httpx.AsyncClient, user: User) -> None:
    res = await client.get("/auth/bankid-identity")
    assert res.status_code == 200
    assert res.json() == {"data": None}

  async def test_returns_the_callers_own_row_without_the_personal_number(self, client: httpx.AsyncClient, session: AsyncSession, user: User) -> None:
    await link(session, user.id, "Anna", "Andersson")
    res = await client.get("/auth/bankid-identity")
    assert res.status_code == 200
    assert res.json() == {"data": {"given_name": "Anna", "surname": "Andersson", "linked_at": LINKED_AT.isoformat()}}
    assert res.headers["cache-control"] == "no-store"

  async def test_never_returns_another_users_row(self, client: httpx.AsyncClient, session: AsyncSession, user: User, other_user: User) -> None:
    await link(session, other_user.id, "Bertil", None)
    assert (await client.get("/auth/bankid-identity")).json() == {"data": None}
    res = await client.get("/auth/bankid-identity", headers=AS_OTHER)
    assert res.json()["data"]["given_name"] == "Bertil"
    assert res.json()["data"]["surname"] is None
