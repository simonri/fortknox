"""Accounted's src/app/api/settings/api-keys/[id]/__tests__/route.test.ts against PATCH /settings/api-keys/{id},
over the real app and database (setup in api_key_routes.py). The TS read the arguments of the replace RPC; these cases
read the arguments the route passed to replace_api_key_allowlist and the rows it left."""

from collections.abc import AsyncIterator
from decimal import Decimal
from typing import Any
from uuid import UUID

import httpx
import pytest
import pytest_asyncio
from api.common.route_context import request_user
from api.models.user import User
from api.tests.auth.api_key_routes import ACTIVE, FOREIGN, MEMBERSHIPS, OTHER, THIRD, Routes, allow, allowlist, insert_key
from fastapi import FastAPI
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio


@pytest.fixture(autouse=True)
def _auth(idp: Any, hosted: pytest.MonkeyPatch) -> None:
  """A factor-less user: the route context lets the session through."""


@pytest_asyncio.fixture
async def anon(app: FastAPI) -> AsyncIterator[None]:
  previous = app.dependency_overrides[request_user]
  app.dependency_overrides[request_user] = lambda: None
  yield
  app.dependency_overrides[request_user] = previous


@pytest_asyncio.fixture
async def key(session: AsyncSession, user: User, routes: Routes) -> str:
  return await insert_key(session, user.id)


async def patch(client: httpx.AsyncClient, key_id: str, body: Any) -> httpx.Response:
  return await client.patch(f"/settings/api-keys/{key_id}", json=body)


def replaced(routes: Routes) -> dict[str, Any]:
  assert len(routes.replaces) == 1
  args = routes.replaces[0]
  return {
    "api_key_id": str(args["api_key_id"]),
    "company_ids": None if args["company_ids"] is None else [str(c) for c in args["company_ids"]],
    "read_only_company_ids": [str(c) for c in args["read_only_company_ids"]],
  }


async def limit_of(session: AsyncSession, key_id: str) -> Any:
  return (await session.execute(text("SELECT unattended_commit_limit FROM api_keys WHERE id = :k"), {"k": key_id})).scalar_one()


class TestLimit:
  async def test_returns_401_when_not_authenticated(self, client: httpx.AsyncClient, key: str, anon: None) -> None:
    assert (await patch(client, key, {"unattended_commit_limit": 5000})).status_code == 401

  async def test_sets_a_ceiling_scoped_to_the_keys_company_and_unrevoked_keys(
    self, client: httpx.AsyncClient, session: AsyncSession, routes: Routes, other_user: User
  ) -> None:
    # A colleague's key in the open company, which the owner may set the limit on.
    await session.execute(text("INSERT INTO company_members (company_id, user_id, role) VALUES (:c, :u, 'member')"), {"c": ACTIVE, "u": other_user.id})
    colleagues = await insert_key(session, other_user.id)
    res = await patch(client, colleagues, {"unattended_commit_limit": 5000})
    assert res.status_code == 200
    assert res.json()["data"] == {"id": colleagues, "unattended_commit_limit": 5000}
    assert await limit_of(session, colleagues) == Decimal("5000.00")
    await session.execute(text("UPDATE api_keys SET revoked_at = now() WHERE id = :k"), {"k": colleagues})
    assert (await patch(client, colleagues, {"unattended_commit_limit": 7000})).status_code == 404
    assert routes.replaces == [] and routes.picker_calls == []

  async def test_returns_404_for_a_colleagues_key_homed_in_another_company_before_any_write(
    self, client: httpx.AsyncClient, session: AsyncSession, other_user: User, routes: Routes
  ) -> None:
    # Visible to an owner of that company, but not addressable from here: neither the open company's key nor the
    # caller's own.
    await session.execute(text("INSERT INTO company_members (company_id, user_id, role) VALUES (:c, :u, 'member')"), {"c": OTHER, "u": other_user.id})
    elsewhere = await insert_key(session, other_user.id, company_id=OTHER)
    assert (await patch(client, elsewhere, {"unattended_commit_limit": 5000})).status_code == 404
    assert await limit_of(session, elsewhere) is None

  async def test_accepts_null_to_clear_the_ceiling(self, client: httpx.AsyncClient, key: str, session: AsyncSession) -> None:
    await session.execute(text("UPDATE api_keys SET unattended_commit_limit = 100 WHERE id = :k"), {"k": key})
    assert (await patch(client, key, {"unattended_commit_limit": None})).status_code == 200
    assert await limit_of(session, key) is None

  async def test_rejects_zero_negatives_and_non_numbers_with_400(self, client: httpx.AsyncClient, key: str) -> None:
    for bad in (0, -1, "5000", {}):
      assert (await patch(client, key, {"unattended_commit_limit": bad})).status_code == 400

  async def test_requires_a_field_rather_than_treating_an_empty_body_as_clear_it(self, client: httpx.AsyncClient, key: str) -> None:
    assert (await patch(client, key, {})).status_code == 400

  async def test_returns_404_when_the_key_belongs_to_another_company_or_is_revoked(self, client: httpx.AsyncClient, routes: Routes) -> None:
    assert (await patch(client, "0b6c7d8e-1111-4222-8333-444455556666", {"unattended_commit_limit": 5000})).status_code == 404

  async def test_returns_500_when_the_update_fails(self, client: httpx.AsyncClient, key: str, session: AsyncSession, monkeypatch: pytest.MonkeyPatch) -> None:
    fail_on(session, monkeypatch, "UPDATE api_keys")
    assert (await patch(client, key, {"unattended_commit_limit": 5000})).status_code == 500

  async def test_answers_its_404_for_a_path_id_that_is_not_a_uuid(self, client: httpx.AsyncClient, routes: Routes) -> None:
    res = await patch(client, "key-1", {"unattended_commit_limit": 5000})
    assert (res.status_code, res.json()["error"]["code"]) == (404, "NOT_FOUND")


class TestCompanyIds:
  @pytest.fixture(autouse=True)
  def _memberships(self, routes: Routes) -> None:
    routes.memberships = list(MEMBERSHIPS)

  async def test_returns_400_for_an_empty_list(self, client: httpx.AsyncClient, key: str, routes: Routes) -> None:
    assert (await patch(client, key, {"company_ids": []})).status_code == 400
    assert routes.replaces == []

  async def test_returns_400_for_a_non_uuid_company_id(self, client: httpx.AsyncClient, key: str, routes: Routes) -> None:
    assert (await patch(client, key, {"company_ids": ["nope"]})).status_code == 400
    assert routes.replaces == []

  async def test_returns_403_for_a_company_the_caller_is_not_a_member_of(self, client: httpx.AsyncClient, key: str, routes: Routes) -> None:
    res = await patch(client, key, {"company_ids": [ACTIVE, FOREIGN]})
    assert res.status_code == 403
    assert (res.json()["error"]["code"], res.json()["error"]["details"]["company_ids"]) == ("FORBIDDEN", [FOREIGN])
    assert routes.replaces == []

  async def test_returns_404_when_the_key_is_not_a_live_key_the_caller_may_address(
    self, client: httpx.AsyncClient, routes: Routes, session: AsyncSession, user: User, other_user: User
  ) -> None:
    await session.execute(text("INSERT INTO company_members (company_id, user_id, role) VALUES (:c, :u, 'member')"), {"c": OTHER, "u": other_user.id})
    colleagues_elsewhere = await insert_key(session, other_user.id, company_id=OTHER)
    revoked = await insert_key(session, user.id)
    await session.execute(text("UPDATE api_keys SET revoked_at = now() WHERE id = :k"), {"k": revoked})
    assert (await patch(client, colleagues_elsewhere, {"company_ids": [ACTIVE]})).status_code == 404
    assert (await patch(client, revoked, {"company_ids": [ACTIVE]})).status_code == 404
    assert routes.replaces == [] and routes.picker_calls == []

  async def test_returns_400_when_the_subset_drops_the_company_the_key_is_listed_under(self, client: httpx.AsyncClient, key: str, routes: Routes) -> None:
    res = await patch(client, key, {"company_ids": [OTHER]})
    assert res.status_code == 400
    assert (res.json()["error"]["code"], res.json()["error"]["details"]["reason"]) == ("VALIDATION_ERROR", "key_company_required")
    assert routes.replaces == []

  async def test_replaces_the_set_for_a_strict_subset_through_one_call(
    self, client: httpx.AsyncClient, key: str, routes: Routes, session: AsyncSession
  ) -> None:
    res = await patch(client, key, {"company_ids": [THIRD, ACTIVE]})
    assert res.status_code == 200
    assert res.json()["data"] == {"id": key, "company_ids": [ACTIVE, THIRD], "read_only_company_ids": None}
    assert replaced(routes) == {"api_key_id": key, "company_ids": [ACTIVE, THIRD], "read_only_company_ids": []}
    assert await allowlist(session, key) == [(ACTIVE, "write"), (THIRD, "write")]

  async def test_clears_every_row_for_null(self, client: httpx.AsyncClient, key: str, routes: Routes, session: AsyncSession) -> None:
    await allow(session, key, ACTIVE)
    res = await patch(client, key, {"company_ids": None})
    assert res.status_code == 200
    assert res.json()["data"]["company_ids"] is None
    assert replaced(routes) == {"api_key_id": key, "company_ids": None, "read_only_company_ids": []}
    assert await allowlist(session, key) == []

  async def test_treats_the_full_membership_set_like_null(self, client: httpx.AsyncClient, key: str, routes: Routes) -> None:
    res = await patch(client, key, {"company_ids": [THIRD, OTHER, ACTIVE]})
    assert res.status_code == 200
    assert res.json()["data"]["company_ids"] is None
    assert replaced(routes) == {"api_key_id": key, "company_ids": None, "read_only_company_ids": []}

  async def test_answers_500_when_the_replace_fails(self, client: httpx.AsyncClient, key: str, routes: Routes, session: AsyncSession) -> None:
    await allow(session, key, ACTIVE)
    await allow(session, key, OTHER)
    routes.replace_error = RuntimeError("boom")
    res = await patch(client, key, {"company_ids": [ACTIVE]})
    assert res.status_code == 500
    assert res.json()["error"]["code"] == "INTERNAL_ERROR"
    assert "data" not in res.json()
    assert await allowlist(session, key) == [(ACTIVE, "write"), (OTHER, "write")]

  async def test_updates_both_fields_in_one_call(self, client: httpx.AsyncClient, key: str, routes: Routes, session: AsyncSession) -> None:
    res = await patch(client, key, {"unattended_commit_limit": 900, "company_ids": [ACTIVE]})
    assert res.status_code == 200
    assert res.json()["data"] == {"id": key, "unattended_commit_limit": 900, "company_ids": [ACTIVE], "read_only_company_ids": None}
    assert await limit_of(session, key) == Decimal("900.00")
    assert replaced(routes) == {"api_key_id": key, "company_ids": [ACTIVE], "read_only_company_ids": []}


class TestReadOnlyCompanyIds:
  @pytest.fixture(autouse=True)
  def _memberships(self, routes: Routes) -> None:
    routes.memberships = list(MEMBERSHIPS)

  async def test_sets_the_levels_exactly_when_both_fields_are_sent(self, client: httpx.AsyncClient, key: str, routes: Routes, session: AsyncSession) -> None:
    res = await patch(client, key, {"company_ids": [OTHER, ACTIVE], "read_only_company_ids": [OTHER]})
    assert res.status_code == 200
    assert res.json()["data"] == {"id": key, "company_ids": [ACTIVE, OTHER], "read_only_company_ids": [OTHER]}
    assert replaced(routes) == {"api_key_id": key, "company_ids": [ACTIVE, OTHER], "read_only_company_ids": [OTHER]}
    assert await allowlist(session, key) == [(ACTIVE, "write"), (OTHER, "read")]

  async def test_keeps_every_company_as_a_list_when_one_is_read_only(self, client: httpx.AsyncClient, key: str, routes: Routes) -> None:
    res = await patch(client, key, {"company_ids": None, "read_only_company_ids": [THIRD]})
    assert res.status_code == 200
    assert res.json()["data"]["company_ids"] == [ACTIVE, OTHER, THIRD]
    assert {k: replaced(routes)[k] for k in ("company_ids", "read_only_company_ids")} == {
      "company_ids": [ACTIVE, OTHER, THIRD],
      "read_only_company_ids": [THIRD],
    }

  async def test_keeps_the_current_read_only_companies_that_stay_selected(
    self, client: httpx.AsyncClient, key: str, routes: Routes, session: AsyncSession
  ) -> None:
    await allow(session, key, ACTIVE)
    await allow(session, key, OTHER, "read")
    await allow(session, key, THIRD, "read")
    assert (await patch(client, key, {"company_ids": [ACTIVE, OTHER]})).status_code == 200
    assert replaced(routes) == {"api_key_id": key, "company_ids": [ACTIVE, OTHER], "read_only_company_ids": [OTHER]}

  async def test_never_lifts_a_read_only_level_by_widening_to_every_company(
    self, client: httpx.AsyncClient, key: str, routes: Routes, session: AsyncSession
  ) -> None:
    await allow(session, key, ACTIVE)
    await allow(session, key, OTHER, "read")
    assert (await patch(client, key, {"company_ids": None})).status_code == 200
    assert replaced(routes) == {"api_key_id": key, "company_ids": [ACTIVE, OTHER, THIRD], "read_only_company_ids": [OTHER]}

  async def test_changes_only_the_levels_when_company_ids_is_omitted(self, client: httpx.AsyncClient, key: str, routes: Routes, session: AsyncSession) -> None:
    await allow(session, key, ACTIVE)
    await allow(session, key, OTHER, "read")
    assert (await patch(client, key, {"read_only_company_ids": []})).status_code == 200
    assert replaced(routes) == {"api_key_id": key, "company_ids": [ACTIVE, OTHER], "read_only_company_ids": []}
    assert await allowlist(session, key) == [(ACTIVE, "write"), (OTHER, "write")]

  async def test_makes_an_unrestricted_key_read_only_in_one_company_by_listing_every_company(self, client: httpx.AsyncClient, key: str, routes: Routes) -> None:
    assert (await patch(client, key, {"read_only_company_ids": [OTHER]})).status_code == 200
    assert replaced(routes) == {"api_key_id": key, "company_ids": [ACTIVE, OTHER, THIRD], "read_only_company_ids": [OTHER]}

  async def test_returns_400_for_a_read_only_company_that_is_not_selected(self, client: httpx.AsyncClient, key: str, routes: Routes) -> None:
    res = await patch(client, key, {"company_ids": [ACTIVE], "read_only_company_ids": [OTHER]})
    assert res.status_code == 400
    assert (res.json()["error"]["code"], res.json()["error"]["details"]["reason"]) == ("VALIDATION_ERROR", "not_selected")
    assert routes.replaces == []

  async def test_returns_403_for_a_read_only_company_the_caller_is_not_a_member_of(self, client: httpx.AsyncClient, key: str, routes: Routes) -> None:
    res = await patch(client, key, {"read_only_company_ids": [FOREIGN]})
    assert res.status_code == 403
    assert res.json()["error"]["details"]["field"] == "read_only_company_ids"
    assert routes.replaces == []

  async def test_returns_400_for_a_non_uuid_read_only_id(self, client: httpx.AsyncClient, key: str, routes: Routes) -> None:
    assert (await patch(client, key, {"read_only_company_ids": ["nope"]})).status_code == 400
    assert routes.replaces == []


class TestOnlyTheOwnerChangesCompanies:
  @pytest_asyncio.fixture
  async def colleagues_key(self, session: AsyncSession, routes: Routes, other_user: User) -> str:
    routes.memberships = list(MEMBERSHIPS)
    await session.execute(text("INSERT INTO company_members (company_id, user_id, role) VALUES (:c, :u, 'admin')"), {"c": ACTIVE, "u": other_user.id})
    key_id = await insert_key(session, other_user.id)
    await allow(session, key_id, ACTIVE)
    return key_id

  async def test_refuses_to_make_a_colleagues_restricted_key_unrestricted(self, client: httpx.AsyncClient, colleagues_key: str, routes: Routes) -> None:
    res = await patch(client, colleagues_key, {"company_ids": None})
    assert res.status_code == 403
    assert (res.json()["error"]["code"], res.json()["error"]["details"]["reason"]) == ("FORBIDDEN", "owner_required")
    assert routes.replaces == [] and routes.picker_calls == []

  async def test_refuses_to_lift_a_read_only_level_on_a_colleagues_key(self, client: httpx.AsyncClient, colleagues_key: str, routes: Routes) -> None:
    assert (await patch(client, colleagues_key, {"read_only_company_ids": []})).status_code == 403
    assert routes.replaces == []

  async def test_writes_nothing_not_even_the_limit_when_a_non_owner_sends_company_fields(
    self, client: httpx.AsyncClient, colleagues_key: str, routes: Routes, session: AsyncSession
  ) -> None:
    assert (await patch(client, colleagues_key, {"unattended_commit_limit": 500, "company_ids": [ACTIVE]})).status_code == 403
    assert await limit_of(session, colleagues_key) is None
    assert routes.replaces == []

  async def test_still_lets_the_owner_edit_the_same_key(self, client: httpx.AsyncClient, key: str, routes: Routes) -> None:
    routes.memberships = list(MEMBERSHIPS)
    assert (await patch(client, key, {"company_ids": None, "read_only_company_ids": []})).status_code == 200
    assert len(routes.replaces) == 1


class TestOwnKeyHomedElsewhere:
  """The byrå cockpit lists a person's own connections across clients, so the key the user edits may be homed in a
  company other than the open one."""

  @pytest_asyncio.fixture
  async def elsewhere(self, session: AsyncSession, user: User, routes: Routes) -> str:
    routes.memberships = list(MEMBERSHIPS)
    return await insert_key(session, user.id, company_id=OTHER)

  async def test_edits_it_anchored_on_its_own_company_not_the_active_one(self, client: httpx.AsyncClient, elsewhere: str, routes: Routes, user: User) -> None:
    assert (await patch(client, elsewhere, {"company_ids": [OTHER, THIRD]})).status_code == 200
    assert replaced(routes) == {"api_key_id": elsewhere, "company_ids": [OTHER, THIRD], "read_only_company_ids": []}
    assert routes.picker_calls == [(user.id, UUID(OTHER))]

  async def test_keeps_its_own_company_in_the_set_whichever_company_is_open(self, client: httpx.AsyncClient, elsewhere: str, routes: Routes) -> None:
    res = await patch(client, elsewhere, {"company_ids": [ACTIVE]})
    assert res.status_code == 400
    assert (res.json()["error"]["details"]["reason"], res.json()["error"]["details"]["company_id"]) == ("key_company_required", OTHER)
    assert routes.replaces == []

  async def test_returns_404_for_a_key_homed_in_a_company_the_caller_has_left(
    self, client: httpx.AsyncClient, session: AsyncSession, user: User, routes: Routes
  ) -> None:
    routes.memberships = [m for m in MEMBERSHIPS if m.company_id != THIRD]
    left = await insert_key(session, user.id, company_id=THIRD)
    assert (await patch(client, left, {"company_ids": None})).status_code == 404
    assert routes.replaces == []

  async def test_sets_the_limit_on_it_filtered_on_its_own_company(self, client: httpx.AsyncClient, elsewhere: str, session: AsyncSession) -> None:
    res = await patch(client, elsewhere, {"unattended_commit_limit": 750})
    assert res.status_code == 200
    assert await limit_of(session, elsewhere) == Decimal("750.00")


def fail_on(session: AsyncSession, monkeypatch: pytest.MonkeyPatch, prefix: str) -> None:
  """The statement starting with `prefix` fails, as the TS's mocked error did."""
  real = session.execute

  async def execute(statement: Any, *args: Any, **kwargs: Any) -> Any:
    if str(statement).strip().startswith(prefix):
      raise RuntimeError("boom")
    return await real(statement, *args, **kwargs)

  monkeypatch.setattr(session, "execute", execute)


class TestRevoke:
  async def revoked(self, session: AsyncSession) -> dict[UUID, bool]:
    return dict((await session.execute(text("SELECT id, revoked_at IS NOT NULL FROM api_keys"))).all())

  async def test_returns_401_when_not_authenticated(self, client: httpx.AsyncClient, key: str, anon: None) -> None:
    assert (await client.delete(f"/settings/api-keys/{key}")).status_code == 401

  async def test_revokes_the_open_companys_key_filtered_on_that_company_and_live_keys(
    self, client: httpx.AsyncClient, session: AsyncSession, other_user: User, routes: Routes
  ) -> None:
    await session.execute(text("INSERT INTO company_members (company_id, user_id, role) VALUES (:c, :u, 'member')"), {"c": ACTIVE, "u": other_user.id})
    colleagues = await insert_key(session, other_user.id)
    assert (await client.delete(f"/settings/api-keys/{colleagues}")).json() == {"success": True}
    assert await self.revoked(session) == {UUID(colleagues): True}

  async def test_revokes_the_callers_own_key_homed_in_another_company(
    self, client: httpx.AsyncClient, session: AsyncSession, user: User, routes: Routes
  ) -> None:
    elsewhere = await insert_key(session, user.id, company_id=OTHER)
    assert (await client.delete(f"/settings/api-keys/{elsewhere}")).json() == {"success": True}
    assert await self.revoked(session) == {UUID(elsewhere): True}

  async def test_leaves_a_colleagues_key_homed_in_another_company_untouched(
    self, client: httpx.AsyncClient, session: AsyncSession, other_user: User, routes: Routes
  ) -> None:
    await session.execute(text("INSERT INTO company_members (company_id, user_id, role) VALUES (:c, :u, 'member')"), {"c": OTHER, "u": other_user.id})
    elsewhere = await insert_key(session, other_user.id, company_id=OTHER)
    # The answer a revoke of a missing or already revoked key always gave.
    assert (await client.delete(f"/settings/api-keys/{elsewhere}")).json() == {"success": True}
    assert await self.revoked(session) == {UUID(elsewhere): False}

  async def test_returns_500_when_the_key_cannot_be_read(
    self, client: httpx.AsyncClient, key: str, session: AsyncSession, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    fail_on(session, monkeypatch, "SELECT id, user_id, company_id FROM api_keys")
    assert (await client.delete(f"/settings/api-keys/{key}")).status_code == 500
    assert await self.revoked(session) == {UUID(key): False}

  async def test_answers_403_not_success_when_the_key_companys_policy_changes_no_row(
    self, client: httpx.AsyncClient, session: AsyncSession, user: User, routes: Routes
  ) -> None:
    # The caller's own key homed in a company where they are not owner or admin.
    own_in_third = await insert_key(session, user.id, company_id=THIRD)
    res = await client.delete(f"/settings/api-keys/{own_in_third}")
    assert res.status_code == 403
    assert "success" not in res.json()
    assert res.json()["error"]["details"] == {"reason": "key_company_admin_required", "company_id": THIRD}
    assert await self.revoked(session) == {UUID(own_in_third): False}

  async def test_returns_500_when_the_revoke_fails(self, client: httpx.AsyncClient, key: str, session: AsyncSession, monkeypatch: pytest.MonkeyPatch) -> None:
    fail_on(session, monkeypatch, "UPDATE api_keys")
    assert (await client.delete(f"/settings/api-keys/{key}")).status_code == 500

  async def test_answers_its_404_for_a_path_id_that_is_not_a_uuid(self, client: httpx.AsyncClient, routes: Routes) -> None:
    res = await client.delete("/settings/api-keys/new")
    assert (res.status_code, res.json()["error"]["code"]) == (404, "NOT_FOUND")
