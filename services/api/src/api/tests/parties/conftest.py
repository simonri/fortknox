"""Shared fixtures for the parties route tests (customers, suppliers, articles, parties).

Accounted's route tests mocked requireAuth, getActiveCompanyId and a queued Supabase client. Here requests run through
the real routes against the migrated database: the `client` fixture authenticates as the test user, `company` is that
user's active company, and a queued Supabase result is the row a test inserts (a queued error is a statement the
database refuses: `refuse`). Owner-module stubs the routes reach are faked with their TS behavior (owner_fakes).
"""

from collections.abc import Iterator
from typing import Any
from uuid import UUID, uuid4

import httpx
import pytest
import pytest_asyncio
from api.common.api_schemas import parties as party_schemas
from api.common.route_context import request_user
from api.models.user import User
from api.tests.parties import owner_fakes
from api.tests.tenancy.conftest import make_company
from fastapi import FastAPI
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio


@pytest.fixture
def vies() -> owner_fakes.Vies:
  return owner_fakes.Vies()


@pytest.fixture
def synced_drafts() -> list[str]:
  return []


@pytest.fixture(autouse=True)
def _owner_fakes(monkeypatch: pytest.MonkeyPatch, vies: owner_fakes.Vies, synced_drafts: list[str]) -> Iterator[None]:
  synced = owner_fakes.install(monkeypatch, vies)
  # The request schemas import the country helpers by name.
  for name in ("normalize_country_code", "default_country_for_party", "check_country_consistency"):
    owner_fakes.fake_if_stubbed(monkeypatch, party_schemas, name, getattr(owner_fakes, name))
  yield
  synced_drafts.extend(synced)


@pytest_asyncio.fixture
async def company(session: AsyncSession, user: User) -> UUID:
  """The test user's active company, which they own, with its company_settings row."""
  company_id = await make_company(session, user)
  await session.execute(
    text("INSERT INTO company_settings (user_id, company_id, company_name) VALUES (:u, :c, 'Acme AB') ON CONFLICT DO NOTHING"),
    {"u": user.id, "c": company_id},
  )
  return company_id


async def anonymous(app: FastAPI, method: str, url: str, **kwargs: Any) -> httpx.Response:
  """A request with no signed-in user (requireAuth's 401)."""
  override = app.dependency_overrides.pop(request_user)
  try:
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as anon:
      return await anon.request(method, url, **kwargs)
  finally:
    app.dependency_overrides[request_user] = override


async def as_viewer(session: AsyncSession, company_id: UUID, user: User) -> None:
  await session.execute(text("UPDATE company_members SET role = 'viewer' WHERE company_id = :c AND user_id = :u"), {"c": company_id, "u": user.id})


async def refuse(session: AsyncSession, table: str, when: str = "BEFORE UPDATE OR INSERT OR DELETE", message: str = "boom", errcode: str | None = None) -> None:
  """Make the database refuse every write to `table` (Accounted's queued `{ error: { message } }`)."""
  using = f" USING ERRCODE = '{errcode}'" if errcode else ""
  name = f"refuse_{table}_{uuid4().hex[:8]}"
  await session.execute(
    text(f"CREATE OR REPLACE FUNCTION pg_temp.{name}() RETURNS trigger LANGUAGE plpgsql AS $$ BEGIN RAISE EXCEPTION '{message}'{using}; END $$")
  )
  await session.execute(text(f"CREATE TRIGGER {name} {when} ON {table} FOR EACH ROW EXECUTE FUNCTION pg_temp.{name}()"))


async def insert_row(session: AsyncSession, table: str, values: dict[str, Any]) -> UUID:
  """Insert one row and return its id."""
  columns = list(values)
  row_id = (
    await session.execute(text(f"INSERT INTO {table} ({', '.join(columns)}) VALUES ({', '.join(':' + c for c in columns)}) RETURNING id"), values)
  ).scalar_one()
  return row_id


async def insert_customer(session: AsyncSession, company_id: UUID, user_id: UUID, **values: Any) -> UUID:
  return await insert_row(session, "customers", {"company_id": company_id, "user_id": user_id, "name": "Acme AB", "customer_type": "swedish_business", **values})


async def insert_supplier(session: AsyncSession, company_id: UUID, user_id: UUID, **values: Any) -> UUID:
  return await insert_row(session, "suppliers", {"company_id": company_id, "user_id": user_id, "name": "Leverantör AB", "supplier_type": "swedish_business", **values})


async def insert_article(session: AsyncSession, company_id: UUID, user_id: UUID, **values: Any) -> UUID:
  return await insert_row(session, "articles", {"company_id": company_id, "user_id": user_id, "name": "Konsulttimme", **values})


async def insert_party(session: AsyncSession, company_id: UUID, user_id: UUID, **values: Any) -> UUID:
  return await insert_row(session, "parties", {"company_id": company_id, "user_id": user_id, "display_name": "Webhallen", **values})


async def row(session: AsyncSession, table: str, row_id: UUID | str) -> dict[str, Any]:
  return dict((await session.execute(text(f"SELECT * FROM {table} WHERE id = :id"), {"id": row_id})).mappings().one())
