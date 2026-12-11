"""The role half of Accounted's api_keys policies on the settings routes (no TS counterpart: the TS route tests mocked
the session client, so RLS never ran). Final policies: api_keys_select `user_id = auth.uid() OR
user_is_company_admin(company_id)` (20260902090000), api_keys_update/_delete `user_is_company_admin(company_id)`
(20260422120000), api_keys_insert `user_id = auth.uid() AND user_is_company_admin(company_id)` (20260902090000).
Each case is the outcome the session client got under those policies."""

from decimal import Decimal
from typing import Any

import httpx
import pytest
from api.models.user import User
from api.tests.auth.api_key_routes import ACTIVE, Routes, insert_key
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio

URL = "/settings/api-keys"


@pytest.fixture(autouse=True)
def _auth(idp: Any, hosted: pytest.MonkeyPatch) -> None:
  """A factor-less user: the route context lets the session through."""


async def _as_member(session: AsyncSession, user: User) -> None:
  await session.execute(text("UPDATE company_members SET role = 'member' WHERE company_id = :c AND user_id = :u"), {"c": ACTIVE, "u": user.id})


async def _colleague_key(session: AsyncSession, other_user: User) -> str:
  await session.execute(text("INSERT INTO company_members (company_id, user_id, role) VALUES (:c, :u, 'admin')"), {"c": ACTIVE, "u": other_user.id})
  return await insert_key(session, other_user.id, name="colleague")


async def _row(session: AsyncSession, key_id: str) -> Any:
  return (await session.execute(text("SELECT revoked_at, unattended_commit_limit FROM api_keys WHERE id = :k"), {"k": key_id})).one()


class TestSelect:
  async def test_a_member_lists_only_their_own_keys(
    self, client: httpx.AsyncClient, routes: Routes, session: AsyncSession, user: User, other_user: User
  ) -> None:
    own = await insert_key(session, user.id, name="own")
    await _colleague_key(session, other_user)
    await _as_member(session, user)
    res = await client.get(URL)
    assert res.status_code == 200
    assert [row["id"] for row in res.json()["data"]] == [own]

  async def test_an_owner_lists_every_key_of_the_company(
    self, client: httpx.AsyncClient, routes: Routes, session: AsyncSession, user: User, other_user: User
  ) -> None:
    own = await insert_key(session, user.id, name="own", created_at="2026-06-05T10:00:00Z")
    colleague = await _colleague_key(session, other_user)
    res = await client.get(URL)
    assert {row["id"] for row in res.json()["data"]} == {own, colleague}


class TestUpdateAndDelete:
  async def test_a_members_revoke_of_their_own_key_changes_nothing_and_answers_403(
    self, client: httpx.AsyncClient, routes: Routes, session: AsyncSession, user: User
  ) -> None:
    # f55bc8614: the update policy refuses by changing no row, and the route no longer says the live key is gone.
    own = await insert_key(session, user.id)
    await _as_member(session, user)
    res = await client.delete(f"{URL}/{own}")
    assert res.status_code == 403
    assert res.json()["error"]["details"] == {"reason": "key_company_admin_required", "company_id": ACTIVE}
    assert (await _row(session, own)).revoked_at is None

  async def test_a_members_revoke_of_a_colleagues_key_reads_as_a_missing_key(
    self, client: httpx.AsyncClient, routes: Routes, session: AsyncSession, user: User, other_user: User
  ) -> None:
    colleague = await _colleague_key(session, other_user)
    await _as_member(session, user)
    assert (await client.delete(f"{URL}/{colleague}")).json() == {"success": True}
    assert (await _row(session, colleague)).revoked_at is None

  async def test_an_owner_revokes_a_colleagues_key(self, client: httpx.AsyncClient, routes: Routes, session: AsyncSession, other_user: User) -> None:
    colleague = await _colleague_key(session, other_user)
    assert (await client.delete(f"{URL}/{colleague}")).status_code == 200
    assert (await _row(session, colleague)).revoked_at is not None

  async def test_a_members_limit_change_reads_as_a_missing_key(self, client: httpx.AsyncClient, routes: Routes, session: AsyncSession, user: User) -> None:
    own = await insert_key(session, user.id)
    await _as_member(session, user)
    res = await client.patch(f"{URL}/{own}", json={"unattended_commit_limit": 5000})
    assert res.status_code == 404
    assert res.json() == {"error": "API-nyckeln hittades inte."}
    assert (await _row(session, own)).unattended_commit_limit is None

  async def test_an_owner_sets_the_limit_on_a_colleagues_key(self, client: httpx.AsyncClient, routes: Routes, session: AsyncSession, other_user: User) -> None:
    colleague = await _colleague_key(session, other_user)
    assert (await client.patch(f"{URL}/{colleague}", json={"unattended_commit_limit": 5000})).status_code == 200
    assert (await _row(session, colleague)).unattended_commit_limit == Decimal("5000.00")

  async def test_a_member_cannot_see_a_colleagues_key_to_edit_its_companies(
    self, client: httpx.AsyncClient, routes: Routes, session: AsyncSession, user: User, other_user: User
  ) -> None:
    colleague = await _colleague_key(session, other_user)
    await _as_member(session, user)
    res = await client.patch(f"{URL}/{colleague}", json={"company_ids": None})
    assert res.status_code == 404
    assert routes.replaces == []

  async def test_an_owner_still_gets_owner_required_for_a_colleagues_key(
    self, client: httpx.AsyncClient, routes: Routes, session: AsyncSession, other_user: User
  ) -> None:
    colleague = await _colleague_key(session, other_user)
    res = await client.patch(f"{URL}/{colleague}", json={"company_ids": None})
    assert res.status_code == 403
    assert routes.replaces == []


class TestInsert:
  async def test_a_created_key_belongs_to_the_caller(self, client: httpx.AsyncClient, routes: Routes, session: AsyncSession, user: User) -> None:
    res = await client.post(URL, json={"name": "mine", "scopes": ["companies:read"]})
    assert res.status_code == 200, res.text
    owner = (await session.execute(text("SELECT user_id FROM api_keys WHERE id = :k"), {"k": res.json()["data"]["id"]})).scalar_one()
    assert owner == user.id
