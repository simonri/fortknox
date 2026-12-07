"""Ports of src/app/api/extensions/[sector]/[slug]/data/__tests__/route.test.ts (7 cases) and
src/app/api/extensions/[sector]/[slug]/settings/__tests__/route.test.ts (4 cases), plus the tenancy cases that close
the extension_data policy rows.

Accounted mocked requireAuth, the company context, the write guard and the Supabase client; here the requests run
through the real routes against the migrated database.

The two upsert "happy path" cases (POST /data, PATCH /settings) mocked the upsert's result. Against the real schema
the upsert's conflict target `(user_id, extension_id, key)` matches no unique constraint (the multi-tenant refactor
moved it to `(company_id, extension_id, key)`), so Postgres refuses it (42P10) and both routes answer 500 with the
mapped message, as Accounted did in production. The ports keep the scenario and pin that outcome (DECISIONS
integrations_core.api.01; FOLLOWUPS).
"""

from typing import Any
from uuid import UUID

import httpx
import pytest
from api.common.route_context import request_user
from api.models.user import User
from api.tests.fixtures.pg import insert_company, insert_company_member, set_active_company
from fastapi import FastAPI
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio

BASE = "/extensions/general/demo"
# get_error_message of a 42P10 (unmapped code): the generic Swedish fallback.
UPSERT_ERROR = "Något gick fel. Försök igen, och kontakta support om det fortsätter."


async def anonymous(app: FastAPI, method: str, url: str, **kwargs: Any) -> httpx.Response:
  override = app.dependency_overrides.pop(request_user)
  try:
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as anon:
      return await anon.request(method, url, **kwargs)
  finally:
    app.dependency_overrides[request_user] = override


async def put_row(session: AsyncSession, user_id: UUID, company_id: UUID, extension_id: str, key: str, value: str) -> None:
  await session.execute(
    text("INSERT INTO extension_data (user_id, company_id, extension_id, key, value) VALUES (:u, :c, :e, :k, CAST(:v AS jsonb))"),
    {"u": user_id, "c": company_id, "e": extension_id, "k": key, "v": value},
  )


async def as_viewer(session: AsyncSession, user: User) -> UUID:
  company_id = await insert_company(session, user.id, name="Läsbolaget AB")
  await insert_company_member(session, company_id, user.id, "viewer")
  await set_active_company(session, user.id, company_id)
  return company_id


class TestDataRoute:
  async def test_get_lists_extension_data(self, client: httpx.AsyncClient, session: AsyncSession, user: User, company: UUID) -> None:
    await put_row(session, user.id, company, "general/demo", "a", "1")

    response = await client.get(f"{BASE}/data")

    assert response.status_code == 200
    data = response.json()["data"]
    assert len(data) == 1
    assert list(data[0]) == ["id", "user_id", "extension_id", "key", "value", "created_at", "updated_at", "company_id"]
    assert (data[0]["key"], data[0]["value"], data[0]["company_id"]) == ("a", 1, str(company))

  async def test_get_filters_by_key_and_by_prefix(self, client: httpx.AsyncClient, session: AsyncSession, user: User, company: UUID) -> None:
    for key in ("sync:1", "sync:2", "other"):
      await put_row(session, user.id, company, "general/demo", key, '"x"')
    await put_row(session, user.id, company, "demo", "sync:3", '"bare extension id"')

    by_key = (await client.get(f"{BASE}/data", params={"key": "other"})).json()["data"]
    by_prefix = (await client.get(f"{BASE}/data", params={"prefix": "SYNC:"})).json()["data"]

    assert [r["key"] for r in by_key] == ["other"]
    assert sorted(r["key"] for r in by_prefix) == ["sync:1", "sync:2"]

  async def test_get_and_delete_read_the_first_of_a_repeated_query_key(
    self, client: httpx.AsyncClient, session: AsyncSession, user: User, company: UUID
  ) -> None:
    # URLSearchParams.get returns the first value; Starlette's QueryParams.get the last.
    for key in ("a", "b", "sync:1", "other:1"):
      await put_row(session, user.id, company, "general/demo", key, "1")

    by_key = (await client.get(f"{BASE}/data?key=a&key=b")).json()["data"]
    by_prefix = (await client.get(f"{BASE}/data?prefix=sync&prefix=other")).json()["data"]
    deleted = await client.delete(f"{BASE}/data?key=a&key=b")

    assert [r["key"] for r in by_key] == ["a"]
    assert [r["key"] for r in by_prefix] == ["sync:1"]
    assert deleted.json() == {"success": True}
    keys = (await session.execute(text("SELECT key FROM extension_data WHERE company_id = :c ORDER BY key"), {"c": company})).scalars().all()
    assert keys == ["b", "other:1", "sync:1"]

  async def test_post_returns_401_when_not_authenticated(self, app: FastAPI, company: UUID) -> None:
    response = await anonymous(app, "POST", f"{BASE}/data", json={"key": "k", "value": 1})
    assert response.status_code == 401

  async def test_post_returns_403_for_a_viewer(self, client: httpx.AsyncClient, session: AsyncSession, user: User) -> None:
    await as_viewer(session, user)
    response = await client.post(f"{BASE}/data", json={"key": "k", "value": 1})
    assert response.status_code == 403

  async def test_post_returns_400_when_key_is_missing(self, client: httpx.AsyncClient, company: UUID) -> None:
    response = await client.post(f"{BASE}/data", json={"value": 1})
    assert response.status_code == 400
    assert response.json() == {"error": "key is required"}

  @pytest.mark.parametrize("key", [[], {}, ["k"], {"a": 1}])
  async def test_post_an_array_or_object_key_is_not_missing(self, client: httpx.AsyncClient, company: UUID, key: Any) -> None:
    # `!key` is false for an array or object, so the body reaches the upsert and its 42P10 500.
    response = await client.post(f"{BASE}/data", json={"key": key, "value": 1})
    assert response.status_code == 500
    assert response.json() == {"error": UPSERT_ERROR}

  @pytest.mark.parametrize("key", [None, "", 0, 0.0, False])
  async def test_post_a_js_falsy_key_is_missing(self, client: httpx.AsyncClient, company: UUID, key: Any) -> None:
    response = await client.post(f"{BASE}/data", json={"key": key, "value": 1})
    assert response.status_code == 400
    assert response.json() == {"error": "key is required"}

  @pytest.mark.parametrize("body", [b'{"key": NaN, "value": 1}', b'{"key":"k","value":Infinity}'])
  async def test_post_a_nan_or_infinity_body_is_not_json(self, client: httpx.AsyncClient, company: UUID, body: bytes) -> None:
    # request.json() throws a SyntaxError on NaN/Infinity, which the wrapper answers with its 500 envelope.
    response = await client.post(f"{BASE}/data", content=body, headers={"content-type": "application/json"})
    assert response.status_code == 500
    assert response.json()["error"]["code"] == "INTERNAL_ERROR"

  async def test_post_upserts_a_key_value_happy_path(self, client: httpx.AsyncClient, session: AsyncSession, company: UUID) -> None:
    # The upsert's conflict target matches no unique constraint: Postgres refuses it (42P10), as it refused
    # Accounted's PostgREST upsert, and nothing is written.
    response = await client.post(f"{BASE}/data", json={"key": "k", "value": 42})

    assert response.status_code == 500
    assert response.json() == {"error": UPSERT_ERROR}
    assert (await session.execute(text("SELECT count(*) FROM extension_data WHERE company_id = :c"), {"c": company})).scalar_one() == 0

  async def test_delete_returns_400_without_a_key_query_param(self, client: httpx.AsyncClient, company: UUID) -> None:
    response = await client.delete(f"{BASE}/data")
    assert response.status_code == 400
    assert response.json() == {"error": "key query parameter is required"}

  async def test_delete_removes_a_key_happy_path(self, client: httpx.AsyncClient, session: AsyncSession, user: User, company: UUID) -> None:
    await put_row(session, user.id, company, "general/demo", "k", "1")
    await put_row(session, user.id, company, "general/demo", "keep", "1")

    response = await client.delete(f"{BASE}/data", params={"key": "k"})

    assert response.status_code == 200
    assert response.json() == {"success": True}
    keys = (await session.execute(text("SELECT key FROM extension_data WHERE company_id = :c"), {"c": company})).scalars().all()
    assert keys == ["keep"]


class TestSettingsRoute:
  async def test_get_returns_the_stored_settings_value(self, client: httpx.AsyncClient, session: AsyncSession, user: User, company: UUID) -> None:
    await put_row(session, user.id, company, "general/demo", "settings", '{"theme": "dark"}')

    response = await client.get(f"{BASE}/settings")

    assert response.status_code == 200
    assert response.json()["data"]["theme"] == "dark"

  async def test_get_returns_an_empty_object_without_settings(self, client: httpx.AsyncClient, company: UUID) -> None:
    response = await client.get(f"{BASE}/settings")
    assert response.json() == {"data": {}}

  async def test_patch_returns_401_when_not_authenticated(self, app: FastAPI, company: UUID) -> None:
    response = await anonymous(app, "PATCH", f"{BASE}/settings", json={"b": 2})
    assert response.status_code == 401

  async def test_patch_returns_403_for_a_viewer(self, client: httpx.AsyncClient, session: AsyncSession, user: User) -> None:
    await as_viewer(session, user)
    response = await client.patch(f"{BASE}/settings", json={"b": 2})
    assert response.status_code == 403

  async def test_patch_a_nan_body_is_not_json(self, client: httpx.AsyncClient, company: UUID) -> None:
    response = await client.patch(f"{BASE}/settings", content=b'{"a": NaN}', headers={"content-type": "application/json"})
    assert response.status_code == 500
    assert response.json()["error"]["code"] == "INTERNAL_ERROR"

  async def test_patch_merges_and_upserts_settings_happy_path(self, client: httpx.AsyncClient, session: AsyncSession, user: User, company: UUID) -> None:
    await put_row(session, user.id, company, "general/demo", "settings", '{"a": 1}')  # existing settings

    response = await client.patch(f"{BASE}/settings", json={"b": 2})

    # The merged upsert is refused by Postgres (42P10) as Accounted's was: 500, the stored settings unchanged.
    assert response.status_code == 500
    assert response.json() == {"error": UPSERT_ERROR}
    stored = (await session.execute(text("SELECT value FROM extension_data WHERE company_id = :c AND key = 'settings'"), {"c": company})).scalar_one()
    assert stored == {"a": 1}


class TestTenancy:
  """extension_data_select/insert/update/delete: a member of company A never reads or deletes company B's rows."""

  async def test_rows_of_another_company_are_neither_listed_nor_deleted(
    self, client: httpx.AsyncClient, session: AsyncSession, user: User, other_user: User, company: UUID
  ) -> None:
    other_company = await insert_company(session, other_user.id, name="Annat AB")
    await insert_company_member(session, other_company, other_user.id, "owner")
    await put_row(session, other_user.id, other_company, "general/demo", "k", '"secret"')
    await put_row(session, other_user.id, other_company, "general/demo", "settings", '{"theme": "light"}')

    listed = (await client.get(f"{BASE}/data")).json()
    settings = (await client.get(f"{BASE}/settings")).json()
    deleted = await client.delete(f"{BASE}/data", params={"key": "k"})

    assert listed == {"data": []}
    assert settings == {"data": {}}
    assert deleted.status_code == 200
    remaining = (await session.execute(text("SELECT count(*) FROM extension_data WHERE company_id = :c"), {"c": other_company})).scalar_one()
    assert remaining == 2

  async def test_writes_never_reach_another_company(self, client: httpx.AsyncClient, session: AsyncSession, other_user: User, company: UUID) -> None:
    other_company = await insert_company(session, other_user.id, name="Annat AB")
    await insert_company_member(session, other_company, other_user.id, "owner")

    await client.post(f"{BASE}/data", json={"key": "k", "value": 1})
    await client.patch(f"{BASE}/settings", json={"b": 2})

    count = (await session.execute(text("SELECT count(*) FROM extension_data WHERE company_id = :c"), {"c": other_company})).scalar_one()
    assert count == 0
