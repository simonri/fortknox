"""Accounted's src/app/api/settings/api-keys/__tests__/route.test.ts against GET/POST /settings/api-keys, over the
real app and database (setup in api_key_routes.py). Where the TS inspected the create RPC's arguments, these cases
read the arguments the route passed to create_api_key_with_allowlist and the rows it wrote."""

from collections.abc import AsyncIterator
from typing import Any
from uuid import UUID

import httpx
import pytest
import pytest_asyncio
from api.api_keys import service
from api.common.route_context import request_user
from api.models.user import User
from api.tests.auth.api_key_routes import ACTIVE, FOREIGN, MEMBERSHIPS, OTHER, THIRD, Routes, allow, allowlist, insert_key
from api.tests.fixtures.pg import insert_company, insert_company_member, insert_user
from fastapi import FastAPI
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio

URL = "/settings/api-keys"


@pytest.fixture(autouse=True)
def _auth(idp: Any, hosted: pytest.MonkeyPatch) -> None:
  """A factor-less user: the route context lets the session through."""


@pytest_asyncio.fixture
async def anon(app: FastAPI) -> AsyncIterator[None]:
  previous = app.dependency_overrides[request_user]
  app.dependency_overrides[request_user] = lambda: None
  yield
  app.dependency_overrides[request_user] = previous


async def post(client: httpx.AsyncClient, body: dict[str, Any]) -> httpx.Response:
  return await client.post(URL, json=body)


def created(routes: Routes) -> dict[str, Any]:
  assert len(routes.creates) == 1
  return routes.creates[0]


def ids(values: list[Any] | None) -> list[str] | None:
  return None if values is None else [str(v) for v in values]


class TestPost:
  async def test_returns_401_when_not_authenticated(self, client: httpx.AsyncClient, routes: Routes, anon: None) -> None:
    assert (await post(client, {"name": "k", "scopes": ["reports:read"]})).status_code == 401

  async def test_returns_400_for_an_invalid_scope(self, client: httpx.AsyncClient, routes: Routes) -> None:
    res = await post(client, {"name": "k", "scopes": ["totally:bogus"]})
    assert res.status_code == 400
    assert res.json()["error"]["code"] == "API_KEY_SCOPE_INVALID"
    assert routes.creates == []

  async def test_truncates_the_name_to_100_utf16_units_as_js_slice_does(self, client: httpx.AsyncClient, routes: Routes, session: AsyncSession) -> None:
    from api.api_keys.endpoints import js_name_slice

    # 98 ASCII + an emoji (2 units) is exactly 100 units: kept whole. One more unit before it cuts the pair, and the
    # dangling half is dropped.
    assert js_name_slice("a" * 98 + "😀" + "tail", 100) == "a" * 98 + "😀"
    assert js_name_slice("a" * 99 + "😀", 100) == "a" * 99
    assert js_name_slice("😀" * 60, 100) == "😀" * 50
    assert js_name_slice("å" * 120, 100) == "å" * 100
    res = await post(client, {"name": "😀" * 60, "scopes": ["reports:read"]})
    assert res.status_code in (200, 201)
    stored = (await session.execute(text("SELECT name FROM api_keys ORDER BY created_at DESC LIMIT 1"))).scalar_one()
    assert stored == "😀" * 50

  async def test_returns_400_for_the_reserved_oauth_marker_name(self, client: httpx.AsyncClient, routes: Routes) -> None:
    res = await post(client, {"name": " MCP-klient (OAuth) ", "scopes": ["reports:read"]})
    assert res.status_code == 400
    assert res.json()["error"]["code"] == "VALIDATION_ERROR"
    assert {k: res.json()["error"]["details"][k] for k in ("field", "reason")} == {"field": "name", "reason": "reserved"}
    assert routes.creates == []

  async def test_returns_409_api_key_sod_conflict_without_acknowledgement(self, client: httpx.AsyncClient, routes: Routes) -> None:
    res = await post(client, {"name": "k", "scopes": ["invoices:write", "pending_operations:approve"]})
    assert res.status_code == 409
    error = res.json()["error"]
    assert error["code"] == "API_KEY_SOD_CONFLICT"
    assert (error["details"]["conflicting_scope"], error["details"]["approve_scope"]) == ("invoices:write", "pending_operations:approve")
    assert routes.creates == []

  async def test_records_sod_acknowledged_at_and_by_when_acknowledge_sod_is_true(self, client: httpx.AsyncClient, routes: Routes, user: User) -> None:
    res = await post(client, {"name": "k", "scopes": ["invoices:write", "pending_operations:approve"], "acknowledge_sod": True})
    assert res.status_code == 200
    assert res.json()["data"]["key"].startswith("gnubok_sk_")
    payload = created(routes)
    assert payload["sod_acknowledged_by"] == user.id
    assert payload["sod_acknowledged_at"] is not None

  async def test_creates_a_clean_key_without_approve_scope_and_no_sod_fields(
    self, client: httpx.AsyncClient, routes: Routes, user: User, session: AsyncSession
  ) -> None:
    res = await post(client, {"name": "reader", "scopes": ["reports:read"]})
    assert res.status_code == 200
    data = res.json()["data"]
    assert data["company_ids"] is None
    assert await allowlist(session, data["id"]) == []
    assert data["created_at"] is not None
    assert data["key"].startswith("gnubok_sk_")
    payload = created(routes)
    assert (payload["sod_acknowledged_at"], payload["sod_acknowledged_by"]) == (None, None)
    assert payload["scopes"] == ["reports:read"]
    assert payload["user_id"] == user.id
    assert (payload["name"], payload["mode"], str(payload["company_id"])) == ("reader", "live", ACTIVE)
    assert (payload["company_ids"], payload["client"], payload["refresh_token_hash"], payload["unattended_commit_limit"]) == (None, None, None, None)
    assert isinstance(payload["key_hash"], str)
    assert data["key"].startswith(payload["key_prefix"])

  async def test_creates_a_test_key_bound_to_the_active_company_with_mode_test(self, client: httpx.AsyncClient, routes: Routes) -> None:
    res = await post(client, {"name": "pilot", "scopes": ["reports:read"], "mode": "test"})
    assert res.status_code == 200
    assert res.json()["data"]["key"].startswith("gnubok_sk_test_")
    assert (created(routes)["mode"], str(created(routes)["company_id"])) == ("test", ACTIVE)

  async def test_returns_quota_exceeded_before_minting_when_10_keys_are_live(
    self, client: httpx.AsyncClient, routes: Routes, user: User, session: AsyncSession
  ) -> None:
    for i in range(10):
      await insert_key(session, user.id, name=f"k{i}")
    res = await post(client, {"name": "k", "scopes": ["reports:read"]})
    assert res.json()["error"]["code"] == "API_KEY_QUOTA_EXCEEDED"
    assert routes.creates == []

  async def test_answers_500_create_failed_and_no_key_when_the_rpc_fails(self, client: httpx.AsyncClient, routes: Routes) -> None:
    routes.create_result = RuntimeError("fk violation")
    res = await post(client, {"name": "k", "scopes": ["reports:read"]})
    assert res.status_code == 500
    assert res.json()["error"]["code"] == "API_KEY_CREATE_FAILED"
    assert "data" not in res.json()

  async def test_answers_500_and_no_key_when_the_rpc_returns_no_id(self, client: httpx.AsyncClient, routes: Routes) -> None:
    routes.create_result = "no id"
    res = await post(client, {"name": "k", "scopes": ["reports:read"]})
    assert res.status_code == 500
    assert res.json()["error"]["code"] == "API_KEY_CREATE_FAILED"
    assert "data" not in res.json()

  async def test_still_returns_the_key_when_the_read_back_fails(self, client: httpx.AsyncClient, routes: Routes, monkeypatch: pytest.MonkeyPatch) -> None:
    async def fail(*args: Any) -> None:
      raise RuntimeError("connection reset")

    monkeypatch.setattr(service, "read_created_key", fail)
    res = await post(client, {"name": "k", "scopes": ["reports:read"]})
    assert res.status_code == 200
    data = res.json()["data"]
    assert data["key"].startswith("gnubok_sk_")
    assert (data["name"], data["mode"], data["created_at"]) == ("k", "live", None)
    assert data["id"]


class TestAdminGate:
  async def test_returns_403_admin_required_when_the_caller_is_only_a_member(self, client: httpx.AsyncClient, routes: Routes) -> None:
    routes.memberships = [MEMBERSHIPS[0].__class__(company_id=ACTIVE, name="Test AB", role="member")]
    res = await post(client, {"name": "k", "scopes": ["reports:read"]})
    assert res.status_code == 403
    assert res.json()["error"]["code"] == "FORBIDDEN"
    assert res.json()["error"]["details"] == {"field": "company_id", "reason": "admin_required", "company_id": ACTIVE}
    assert routes.creates == []

  async def test_returns_403_when_the_allowlist_binds_the_key_to_a_member_only_company(self, client: httpx.AsyncClient, routes: Routes) -> None:
    routes.memberships = list(MEMBERSHIPS)
    res = await post(client, {"name": "k", "scopes": ["reports:read"], "company_ids": [THIRD]})
    assert res.status_code == 403
    assert {k: res.json()["error"]["details"][k] for k in ("reason", "company_id")} == {"reason": "admin_required", "company_id": THIRD}
    assert routes.creates == []

  async def test_returns_500_rather_than_minting_when_the_membership_list_cannot_be_read(self, client: httpx.AsyncClient, routes: Routes) -> None:
    routes.memberships = RuntimeError("connection reset")
    assert (await post(client, {"name": "k", "scopes": ["reports:read"]})).status_code == 500
    assert routes.creates == []


class TestCompanyIds:
  @pytest.fixture(autouse=True)
  def _memberships(self, routes: Routes) -> None:
    routes.memberships = list(MEMBERSHIPS)

  async def test_returns_400_for_a_non_uuid_company_id(self, client: httpx.AsyncClient, routes: Routes) -> None:
    res = await post(client, {"name": "k", "scopes": ["reports:read"], "company_ids": ["not-a-uuid"]})
    assert res.status_code == 400
    assert (res.json()["error"]["code"], res.json()["error"]["details"]["field"]) == ("VALIDATION_ERROR", "company_ids")
    assert routes.creates == []

  async def test_returns_400_for_an_empty_list(self, client: httpx.AsyncClient, routes: Routes) -> None:
    res = await post(client, {"name": "k", "scopes": ["reports:read"], "company_ids": []})
    assert res.status_code == 400
    assert res.json()["error"]["details"]["field"] == "company_ids"
    assert routes.creates == []

  async def test_returns_403_when_an_id_is_not_a_membership(self, client: httpx.AsyncClient, routes: Routes) -> None:
    res = await post(client, {"name": "k", "scopes": ["reports:read"], "company_ids": [ACTIVE, FOREIGN]})
    assert res.status_code == 403
    assert res.json()["error"]["details"]["company_ids"] == [FOREIGN]
    assert routes.creates == []

  async def test_passes_the_strict_subset_and_keeps_the_active_company_as_default(
    self, client: httpx.AsyncClient, routes: Routes, session: AsyncSession
  ) -> None:
    res = await post(client, {"name": "k", "scopes": ["reports:read"], "company_ids": [THIRD, ACTIVE]})
    assert res.status_code == 200
    assert res.json()["data"]["company_ids"] == [ACTIVE, THIRD]
    assert str(created(routes)["company_id"]) == ACTIVE
    assert ids(created(routes)["company_ids"]) == [ACTIVE, THIRD]
    assert await allowlist(session, res.json()["data"]["id"]) == [(ACTIVE, "write"), (THIRD, "write")]

  async def test_binds_the_key_to_the_first_selected_company_when_the_active_one_is_left_out(self, client: httpx.AsyncClient, routes: Routes) -> None:
    res = await post(client, {"name": "k", "scopes": ["reports:read"], "company_ids": [THIRD, OTHER]})
    assert res.status_code == 200
    assert str(created(routes)["company_id"]) == OTHER
    assert ids(created(routes)["company_ids"]) == [OTHER, THIRD]

  async def test_passes_none_when_every_membership_is_selected(self, client: httpx.AsyncClient, routes: Routes) -> None:
    res = await post(client, {"name": "k", "scopes": ["reports:read"], "company_ids": [THIRD, OTHER, ACTIVE]})
    assert res.status_code == 200
    assert res.json()["data"]["company_ids"] is None
    assert (str(created(routes)["company_id"]), created(routes)["company_ids"]) == (ACTIVE, None)

  async def test_answers_500_and_no_key_when_the_rpc_refuses_the_allowlist(
    self, client: httpx.AsyncClient, routes: Routes, session: AsyncSession, user: User
  ) -> None:
    # The RPC's own membership re-check: the picker said member, the database says not.
    await session.execute(text("DELETE FROM company_members WHERE company_id = :c AND user_id = :u"), {"c": ACTIVE, "u": user.id})
    # The active company the route resolves must still be one the caller belongs to.
    routes.active = UUID(OTHER)
    res = await post(client, {"name": "k", "scopes": ["reports:read"], "company_ids": [ACTIVE]})
    assert res.status_code == 500
    assert res.json()["error"]["code"] == "API_KEY_CREATE_FAILED"
    assert "data" not in res.json()
    assert (await session.execute(text("SELECT count(*) FROM api_keys"))).scalar_one() == 0


class TestReadOnlyCompanyIds:
  @pytest.fixture(autouse=True)
  def _memberships(self, routes: Routes) -> None:
    routes.memberships = list(MEMBERSHIPS)

  async def create(self, client: httpx.AsyncClient, **body: Any) -> httpx.Response:
    return await post(client, {"name": "k", "scopes": ["reports:read", "invoices:write"], **body})

  async def test_passes_the_read_only_companies_to_the_same_create_call(self, client: httpx.AsyncClient, routes: Routes, session: AsyncSession) -> None:
    res = await self.create(client, company_ids=[ACTIVE, OTHER], read_only_company_ids=[OTHER])
    assert res.status_code == 200
    assert (res.json()["data"]["company_ids"], res.json()["data"]["read_only_company_ids"]) == ([ACTIVE, OTHER], [OTHER])
    assert (ids(created(routes)["company_ids"]), ids(created(routes)["read_only_company_ids"])) == ([ACTIVE, OTHER], [OTHER])
    assert await allowlist(session, res.json()["data"]["id"]) == [(ACTIVE, "write"), (OTHER, "read")]

  async def test_treats_omitted_company_ids_as_every_company_and_keeps_the_key_restricted(self, client: httpx.AsyncClient, routes: Routes) -> None:
    res = await self.create(client, read_only_company_ids=[THIRD])
    assert res.status_code == 200
    assert (ids(created(routes)["company_ids"]), ids(created(routes)["read_only_company_ids"])) == ([ACTIVE, OTHER, THIRD], [THIRD])

  async def test_stays_unrestricted_with_no_read_only_company(self, client: httpx.AsyncClient, routes: Routes) -> None:
    for read_only in (None, []):
      routes.creates.clear()
      res = await self.create(client, read_only_company_ids=read_only)
      assert res.status_code == 200
      assert (created(routes)["company_ids"], created(routes)["read_only_company_ids"]) == (None, None)

  async def test_returns_400_for_a_read_only_company_outside_the_selection(self, client: httpx.AsyncClient, routes: Routes) -> None:
    res = await self.create(client, company_ids=[ACTIVE], read_only_company_ids=[OTHER])
    assert res.status_code == 400
    assert (res.json()["error"]["code"], res.json()["error"]["details"]["reason"]) == ("VALIDATION_ERROR", "not_selected")
    assert routes.creates == []

  async def test_returns_403_for_a_read_only_company_the_caller_is_not_a_member_of(self, client: httpx.AsyncClient, routes: Routes) -> None:
    res = await self.create(client, read_only_company_ids=[FOREIGN])
    assert res.status_code == 403
    assert res.json()["error"]["details"]["company_ids"] == [FOREIGN]
    assert routes.creates == []

  async def test_returns_400_for_a_malformed_read_only_list(self, client: httpx.AsyncClient, routes: Routes) -> None:
    for read_only in (["nope"], "x"):
      res = await self.create(client, read_only_company_ids=read_only)
      assert res.status_code == 400
      assert res.json()["error"]["details"]["field"] == "read_only_company_ids"
    assert routes.creates == []


class TestGet:
  async def test_returns_401_when_not_authenticated(self, client: httpx.AsyncClient, routes: Routes, anon: None) -> None:
    assert (await client.get(URL)).status_code == 401

  async def test_adds_company_ids_per_key_and_the_picker_companies_in_meta(
    self, client: httpx.AsyncClient, routes: Routes, session: AsyncSession, user: User, other_user: User
  ) -> None:
    routes.memberships = list(MEMBERSHIPS)
    await session.execute(text("INSERT INTO company_members (company_id, user_id, role) VALUES (:c, :u, 'admin')"), {"c": ACTIVE, "u": other_user.id})
    restricted = await insert_key(session, user.id, name="restricted", created_at="2026-06-05T10:00:00Z")
    open_ = await insert_key(session, other_user.id, name="open", created_at="2026-06-04T10:00:00Z")
    await allow(session, restricted, ACTIVE)
    await allow(session, restricted, THIRD, "read")

    res = await client.get(URL)
    assert res.status_code == 200
    body = res.json()
    rows = {row["id"]: row for row in body["data"]}
    assert [row["id"] for row in body["data"]] == [restricted, open_]
    assert {k: rows[restricted][k] for k in ("company_ids", "read_only_company_ids", "is_own")} == {
      "company_ids": [ACTIVE, THIRD],
      "read_only_company_ids": [THIRD],
      "is_own": True,
    }
    assert {k: rows[open_][k] for k in ("company_ids", "read_only_company_ids", "is_own")} == {
      "company_ids": None,
      "read_only_company_ids": None,
      "is_own": False,
    }
    assert all("user_id" not in row for row in body["data"])
    assert body["meta"]["companies"] == [
      {"company_id": ACTIVE, "name": "Aktiva AB", "is_active": True},
      {"company_id": OTHER, "name": "Andra AB", "is_active": False},
      {"company_id": THIRD, "name": "Tredje AB", "is_active": False},
    ]
    assert routes.picker_calls == [(user.id, routes.active)]

  async def test_skips_the_allowlist_query_when_there_are_no_keys(self, client: httpx.AsyncClient, routes: Routes) -> None:
    res = await client.get(URL)
    assert res.status_code == 200
    assert res.json()["data"] == []
    assert len(res.json()["meta"]["companies"]) == 1

  async def test_returns_401_when_not_authenticated_in_the_oauth_listing(self, client: httpx.AsyncClient, routes: Routes, anon: None) -> None:
    # The TS file's second describe block (OAuth-minted keys) repeats the unauthenticated GET.
    res = await client.get(URL)
    assert res.status_code == 401
    assert routes.picker_calls == []

  async def test_marks_oauth_minted_keys_as_sign_ins_and_keeps_their_client(
    self, client: httpx.AsyncClient, routes: Routes, session: AsyncSession, user: User
  ) -> None:
    k1 = await insert_key(session, user.id, name="MCP-klient (OAuth)", client="chatgpt", created_at="2026-06-05T10:00:00Z")
    k2 = await insert_key(session, user.id, name="Bokslutsskript", created_at="2026-06-04T10:00:00Z")
    # Another company's key that does not reach this one never shows.
    other_company = await insert_key(session, user.id, company_id=OTHER, name="other company")
    await allow(session, other_company, OTHER)
    res = await client.get(URL)
    assert res.status_code == 200
    assert [(r["id"], r["source"], r["client"]) for r in res.json()["data"]] == [(k1, "signin", "chatgpt"), (k2, "manual", None)]

  async def test_returns_500_when_the_list_read_fails(self, client: httpx.AsyncClient, routes: Routes, monkeypatch: pytest.MonkeyPatch) -> None:
    async def fail(*args: Any, **kwargs: Any) -> None:
      raise RuntimeError("boom")

    monkeypatch.setattr(service, "list_company_keys", fail)
    assert (await client.get(URL)).status_code == 500


async def colleague(session: AsyncSession, company_id: str, *, full_name: str | None = None, email: str | None = None, role: str = "member") -> UUID:
  """Another member of `company_id`, with the profile name and e-mail a key row is named by."""
  user_id = await insert_user(session)
  await session.execute(text("INSERT INTO company_members (company_id, user_id, role) VALUES (:c, :u, :r)"), {"c": company_id, "u": user_id, "r": role})
  await session.execute(
    text("""
      INSERT INTO profiles (id, email, full_name) VALUES (:u, COALESCE(:e, :fallback), :n)
      ON CONFLICT (id) DO UPDATE SET full_name = EXCLUDED.full_name, email = EXCLUDED.email
    """),
    {"n": full_name, "e": email, "fallback": f"{user_id}@test.invalid", "u": user_id},
  )
  return user_id


async def service_account(session: AsyncSession, company_id: str, sponsor: UUID, name: str) -> UUID:
  return (
    await session.execute(
      text("INSERT INTO service_accounts (company_id, name, sponsor_user_id, created_by) VALUES (:c, :n, :u, :u) RETURNING id"),
      {"c": company_id, "n": name, "u": sponsor},
    )
  ).scalar_one()


async def service_account_key(session: AsyncSession, sponsor: UUID, company_id: str, account: UUID, *, created_at: str) -> str:
  key, key_hash, prefix = service.generate_api_key()
  return str(
    (
      await session.execute(
        text("""
          INSERT INTO api_keys (user_id, company_id, key_hash, key_prefix, name, service_account_id, created_at)
          VALUES (:u, :c, :h, :p, 'Nyckel 1', :sa, CAST(CAST(:at AS text) AS timestamptz)) RETURNING id
        """),
        {"u": sponsor, "c": company_id, "h": key_hash, "p": prefix, "sa": account, "at": created_at},
      )
    ).scalar_one()
  )


class TestGetNames:
  """The names a row carries (f55bc8614): its service account, a colleague's key's owner, a partner sign-in's partner."""

  async def test_names_a_service_account_keys_account_and_none_for_a_persons_key(
    self, client: httpx.AsyncClient, routes: Routes, session: AsyncSession, user: User
  ) -> None:
    account = await service_account(session, ACTIVE, user.id, "Nattlig synk")
    sa_key = await service_account_key(session, user.id, ACTIVE, account, created_at="2026-10-16T10:00:00Z")
    person = await insert_key(session, user.id, name="Min nyckel", created_at="2026-10-15T10:00:00Z")
    rows = (await client.get(URL)).json()["data"]
    assert [(r["id"], r["service_account"]) for r in rows] == [(sa_key, {"id": str(account), "name": "Nattlig synk"}), (person, None)]
    # The raw columns are folded into service_account, not returned beside it.
    assert all("service_account_id" not in r and "company_id" not in r for r in rows)

  async def test_names_a_colleagues_key_by_full_name_else_email_and_never_the_callers_own(
    self, client: httpx.AsyncClient, routes: Routes, session: AsyncSession, user: User
  ) -> None:
    anna = await colleague(session, ACTIVE, full_name="Anna Andersson")
    bo = await colleague(session, ACTIVE, full_name="  ", email="bo@example.se")
    sponsor = await colleague(session, ACTIVE, full_name="Sponsor Svensson", role="admin")
    own = await insert_key(session, user.id, name="MCP-klient (OAuth)", client="local", created_at="2026-10-21T11:36:59Z")
    annas = await insert_key(session, anna, name="MCP-klient (OAuth)", client="claude", created_at="2026-10-19T15:00:24Z")
    bos = await insert_key(session, bo, name="MCP-klient (OAuth)", client="chatgpt", created_at="2026-10-18T09:00:00Z")
    account = await service_account(session, ACTIVE, sponsor, "Nattlig synk")
    sa_key = await service_account_key(session, sponsor, ACTIVE, account, created_at="2026-10-17T09:00:00Z")
    rows = (await client.get(URL)).json()["data"]
    assert [(r["id"], r["is_own"], r["owner_name"]) for r in rows] == [
      (own, True, None),
      (annas, False, "Anna Andersson"),
      (bos, False, "bo@example.se"),
      (sa_key, False, None),
    ]

  async def test_names_a_partners_key_by_the_partner_and_no_other_key(
    self, client: httpx.AsyncClient, routes: Routes, session: AsyncSession, user: User
  ) -> None:
    await session.execute(text("INSERT INTO oauth_partner_clients (slug, name, host, path, match) VALUES ('acme', 'Acme', 'acme.example.com', '/cb', 'exact')"))
    acme = await insert_key(session, user.id, name="MCP-klient (OAuth)", client="partner:acme", created_at="2026-11-19T12:00:00Z")
    gone = await insert_key(session, user.id, name="MCP-klient (OAuth)", client="partner:unknown", created_at="2026-11-18T12:00:00Z")
    claude = await insert_key(session, user.id, name="MCP-klient (OAuth)", client="claude", created_at="2026-11-17T12:00:00Z")
    rows = (await client.get(URL)).json()["data"]
    assert [(r["id"], r["client"], r["client_label"]) for r in rows] == [
      (acme, "partner:acme", "Acme"),
      (gone, "partner:unknown", None),
      (claude, "claude", None),
    ]

  async def test_reads_no_profiles_when_every_key_is_the_callers_own(
    self, client: httpx.AsyncClient, routes: Routes, session: AsyncSession, user: User, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    await insert_key(session, user.id, name="Min nyckel")
    real = session.execute

    async def execute(statement: Any, *args: Any, **kwargs: Any) -> Any:
      assert "FROM profiles" not in str(statement) and "FROM service_accounts" not in str(statement)
      return await real(statement, *args, **kwargs)

    monkeypatch.setattr(session, "execute", execute)
    assert (await client.get(URL)).status_code == 200

  async def test_still_lists_the_keys_unnamed_when_the_owner_names_cannot_be_read(
    self, client: httpx.AsyncClient, routes: Routes, session: AsyncSession, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    anna = await colleague(session, ACTIVE, full_name="Anna Andersson")
    annas = await insert_key(session, anna, name="MCP-klient (OAuth)", client="claude")
    real = session.execute

    async def execute(statement: Any, *args: Any, **kwargs: Any) -> Any:
      if "FROM profiles" in str(statement):
        raise RuntimeError("boom")
      return await real(statement, *args, **kwargs)

    monkeypatch.setattr(session, "execute", execute)
    res = await client.get(URL)
    assert res.status_code == 200
    assert [(r["id"], r["is_own"], r["owner_name"]) for r in res.json()["data"]] == [(annas, False, None)]


class TestGetOwnKeysHomedElsewhere:
  """A sign-in made while one company was open reaches every company it was given, so the open company's list shows
  it too, not only the company where it was made."""

  async def test_lists_an_own_key_that_reaches_the_active_company_newest_first_and_leaves_out_the_ones_that_do_not(
    self, client: httpx.AsyncClient, routes: Routes, session: AsyncSession, user: User
  ) -> None:
    routes.memberships = list(MEMBERSHIPS)
    anna = await colleague(session, ACTIVE, full_name="Anna Andersson")
    here = await insert_key(session, anna, name="MCP-klient (OAuth)", created_at="2026-11-10T10:00:00Z")
    open_ = await insert_key(session, user.id, company_id=OTHER, name="MCP-klient (OAuth)", created_at="2026-11-19T13:37:00Z")
    picked = await insert_key(session, user.id, company_id=THIRD, name="MCP-klient (OAuth)", created_at="2026-11-05T10:00:00Z")
    await allow(session, picked, THIRD)
    await allow(session, picked, ACTIVE, "read")
    not_here = await insert_key(session, user.id, company_id=OTHER, name="MCP-klient (OAuth)", created_at="2026-11-04T10:00:00Z")
    await allow(session, not_here, OTHER)
    # A company the caller has left (not in the picker), and a service account's key: neither follows the caller.
    left_company = await insert_company(session, user.id)
    await insert_company_member(session, left_company, user.id, "owner")
    await insert_key(session, user.id, company_id=str(left_company), created_at="2026-11-03T10:00:00Z")
    account = await service_account(session, OTHER, user.id, "Synk")
    await service_account_key(session, user.id, OTHER, account, created_at="2026-11-02T10:00:00Z")

    res = await client.get(URL)
    assert res.status_code == 200
    rows = res.json()["data"]
    assert [r["id"] for r in rows] == [open_, here, picked]
    assert {k: rows[0][k] for k in ("is_own", "company_ids", "source")} == {"is_own": True, "company_ids": None, "source": "signin"}
    # The allowlist in its rows' order (created_at, then company id: both rows were written at once here).
    assert (rows[2]["company_ids"], rows[2]["read_only_company_ids"]) == ([ACTIVE, THIRD], [ACTIVE])
    assert all("company_id" not in r and "user_id" not in r for r in rows)

  async def test_keeps_the_list_as_it_was_when_no_own_key_is_homed_elsewhere(
    self, client: httpx.AsyncClient, routes: Routes, session: AsyncSession, user: User
  ) -> None:
    a = await insert_key(session, user.id, created_at="2026-11-09T10:00:00Z")
    b = await insert_key(session, user.id, created_at="2026-11-01T10:00:00Z")
    # No duplicate of the caller's key homed here.
    assert [r["id"] for r in (await client.get(URL)).json()["data"]] == [a, b]

  async def test_returns_500_when_the_own_keys_cannot_be_read(self, client: httpx.AsyncClient, routes: Routes, monkeypatch: pytest.MonkeyPatch) -> None:
    async def fail(*args: Any, **kwargs: Any) -> None:
      raise RuntimeError("boom")

    monkeypatch.setattr(service, "list_own_keys", fail)
    assert (await client.get(URL)).status_code == 500


class TestGetMine:
  """GET ?scope=mine (the byrå cockpit): a person's own connections, wherever each one is homed."""

  async def test_returns_401_when_not_authenticated(self, client: httpx.AsyncClient, routes: Routes, anon: None) -> None:
    assert (await client.get(f"{URL}?scope=mine")).status_code == 401

  async def test_returns_400_for_an_unknown_scope(self, client: httpx.AsyncClient, routes: Routes, monkeypatch: pytest.MonkeyPatch) -> None:
    async def never(*args: Any, **kwargs: Any) -> None:
      raise AssertionError("read")

    monkeypatch.setattr(service, "list_own_keys", never)
    monkeypatch.setattr(service, "list_company_keys", never)
    assert (await client.get(f"{URL}?scope=everyone")).status_code == 400

  async def test_lists_the_callers_own_keys_in_every_company_they_belong_to_not_the_active_companys(
    self, client: httpx.AsyncClient, routes: Routes, session: AsyncSession, user: User
  ) -> None:
    routes.memberships = list(MEMBERSHIPS)
    in_active = await insert_key(session, user.id, name="MCP-klient (OAuth)", created_at="2026-10-16T10:00:03Z")
    in_other = await insert_key(session, user.id, company_id=OTHER, name="MCP-klient (OAuth)", created_at="2026-10-16T10:00:02Z")
    await allow(session, in_other, OTHER)
    left_company = await insert_company(session, user.id)
    await insert_company_member(session, left_company, user.id, "owner")
    await insert_key(session, user.id, company_id=str(left_company), created_at="2026-10-16T10:00:01Z")
    # A colleague's key in the active company is not the caller's connection.
    anna = await colleague(session, ACTIVE, full_name="Anna Andersson")
    await insert_key(session, anna)

    res = await client.get(f"{URL}?scope=mine")
    assert res.status_code == 200
    body = res.json()
    assert [r["id"] for r in body["data"]] == [in_active, in_other]
    assert all(r["is_own"] is True for r in body["data"])
    assert (body["data"][1]["company_ids"], body["data"][1]["source"]) == ([OTHER], "signin")
    assert all("company_id" not in r and "user_id" not in r for r in body["data"])
    assert [c["company_id"] for c in body["meta"]["companies"]] == [ACTIVE, OTHER, THIRD]

  async def test_names_service_accounts_within_the_companies_the_listed_keys_are_homed_in(
    self, client: httpx.AsyncClient, routes: Routes, session: AsyncSession, user: User
  ) -> None:
    routes.memberships = list(MEMBERSHIPS)
    account = await service_account(session, OTHER, user.id, "Nattlig synk")
    sa_key = await service_account_key(session, user.id, OTHER, account, created_at="2026-10-16T10:00:01Z")
    await insert_key(session, user.id, created_at="2026-10-16T10:00:00Z")
    rows = (await client.get(f"{URL}?scope=mine")).json()["data"]
    assert (rows[0]["id"], rows[0]["service_account"]) == (sa_key, {"id": str(account), "name": "Nattlig synk"})


class TestMfaStepUp:
  """with_route_context runs require_auth (Accounted's wrapper called requireAuth): an AAL1 session of a user with a
  verified factor cannot reach a company route on hosted."""

  async def test_refuses_an_aal1_session_of_a_user_with_a_verified_factor(self, client: httpx.AsyncClient, routes: Routes, idp: Any, app: Any) -> None:
    from api.auth.identity import Factor
    from api.auth.session_gate import api_session_gate

    idp.add_user("auth0|test-user", "test@example.com", factors=[Factor(id="f1", factor_type="totp", status="verified")])
    # The route's own require_auth answer: the session gate in front (Accounted's proxy) refuses first with
    # 'MFA-verifiering krävs.', tested in test_session_gate_db.py.
    app.dependency_overrides[api_session_gate] = lambda: None
    try:
      res = await post(client, {"name": "k", "scopes": ["reports:read"]})
    finally:
      app.dependency_overrides.pop(api_session_gate, None)
    assert res.status_code == 403
    assert res.json() == {"error": "MFA verification required"}
    assert "x-request-id" in res.headers
    assert routes.creates == []
