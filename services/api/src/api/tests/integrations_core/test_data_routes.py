"""Port of src/app/api/extensions/[sector]/[slug]/data/__tests__/route.test.ts (7 cases), plus the tenancy cases that
close the extension_data policy rows. (The settings route and its test were deleted upstream.)

Accounted mocked requireAuth, the company context, the write guard and the Supabase client; here the requests run
through the real routes against the migrated database.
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

  @pytest.mark.parametrize(("key", "stored"), [([], "[]"), ({}, "{}"), (["k"], '["k"]'), ({"a": 1}, '{"a":1}')])
  async def test_post_an_array_or_object_key_is_not_missing(self, client: httpx.AsyncClient, company: UUID, key: Any, stored: str) -> None:
    # `!key` is false for an array or object, so the body reaches the upsert, which binds it to the text column as
    # its JSON.
    response = await client.post(f"{BASE}/data", json={"key": key, "value": 1})
    assert response.status_code == 200
    assert response.json()["data"]["key"] == stored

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

  async def test_post_upserts_a_key_value_happy_path(self, client: httpx.AsyncClient, session: AsyncSession, user: User, company: UUID) -> None:
    first = await client.post(f"{BASE}/data", json={"key": "k", "value": 42})
    # The second write of the key updates the row (conflict target company_id, extension_id, key).
    second = await client.post(f"{BASE}/data", json={"key": "k", "value": {"n": 43}})

    assert first.status_code == 200
    assert first.json()["data"]["value"] == 42
    data = second.json()["data"]
    assert second.status_code == 200
    assert list(data) == ["id", "user_id", "extension_id", "key", "value", "created_at", "updated_at", "company_id"]
    assert data["id"] == first.json()["data"]["id"]
    assert (data["user_id"], data["company_id"], data["extension_id"], data["key"], data["value"]) == (
      str(user.id),
      str(company),
      "general/demo",
      "k",
      {"n": 43},
    )
    rows = (await session.execute(text("SELECT key, value FROM extension_data WHERE company_id = :c"), {"c": company})).all()
    assert [tuple(r) for r in rows] == [("k", {"n": 43})]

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


class TestTenancy:
  """extension_data_select/insert/update/delete: a member of company A never reads or deletes company B's rows."""

  async def test_rows_of_another_company_are_neither_listed_nor_deleted(
    self, client: httpx.AsyncClient, session: AsyncSession, user: User, other_user: User, company: UUID
  ) -> None:
    other_company = await insert_company(session, other_user.id, name="Annat AB")
    await insert_company_member(session, other_company, other_user.id, "owner")
    await put_row(session, other_user.id, other_company, "general/demo", "k", '"secret"')

    listed = (await client.get(f"{BASE}/data")).json()
    deleted = await client.delete(f"{BASE}/data", params={"key": "k"})

    assert listed == {"data": []}
    assert deleted.status_code == 200
    remaining = (await session.execute(text("SELECT count(*) FROM extension_data WHERE company_id = :c"), {"c": other_company})).scalar_one()
    assert remaining == 1

  async def test_writes_never_reach_another_company(self, client: httpx.AsyncClient, session: AsyncSession, other_user: User, company: UUID) -> None:
    other_company = await insert_company(session, other_user.id, name="Annat AB")
    await insert_company_member(session, other_company, other_user.id, "owner")

    written = await client.post(f"{BASE}/data", json={"key": "k", "value": 1})

    assert written.status_code == 200
    count = (await session.execute(text("SELECT count(*) FROM extension_data WHERE company_id = :c"), {"c": other_company})).scalar_one()
    assert count == 0
