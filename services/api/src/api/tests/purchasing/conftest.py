"""Shared fixtures for the purchasing route tests.

Accounted's route tests mocked requireAuth, getActiveCompanyId, the company role and the Supabase client with queued
results per query. Here requests run through the real routes against the migrated database: `client` authenticates
as the test user, `company` is that user's active company (owner), and a queued Supabase row is a row the test
inserts. Owner-module stubs the routes reach are faked with their TS behavior while they are stubs (fake_if_stubbed:
the ledger and banking fakes, plus purchasing_fakes for the invoicing, agent and salary pieces purchasing calls), so
the cases run the real port once the owner lands.
"""

from collections.abc import Iterator
from typing import Any
from uuid import UUID

import httpx
import pytest
import pytest_asyncio
from api.common.token_rate_limit import create_token_rate_limiter
from api.models.user import User
from api.supplier_invoices import attest_link_route, jobs
from api.tests.banking import conftest as banking_conftest
from api.tests.ledger import owner_fakes
from api.tests.purchasing import purchasing_fakes
from api.tests.purchasing.attest_fakes import recorded_decisions
from api.tests.purchasing.attest_world import Doors
from api.tests.tenancy.conftest import make_company
from fastapi import FastAPI
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio


@pytest.fixture(autouse=True)
def _owner_fakes(monkeypatch: pytest.MonkeyPatch) -> None:
  owner_fakes.install(monkeypatch)
  banking_conftest.install(monkeypatch)
  purchasing_fakes.install(monkeypatch)


@pytest_asyncio.fixture
async def company(session: AsyncSession, user: User) -> UUID:
  """The test user's active company, which they own."""
  return await make_company(session, user)


@pytest.fixture
def doors(app: FastAPI, client: httpx.AsyncClient, session: AsyncSession, monkeypatch: pytest.MonkeyPatch) -> Iterator[Doors]:
  monkeypatch.setattr(attest_link_route, "limiter", create_token_rate_limiter(max=30, window_ms=600_000))
  with recorded_decisions(monkeypatch):
    yield Doors(app, client, session)


@pytest.fixture
def cron_session(session: AsyncSession, monkeypatch: pytest.MonkeyPatch) -> None:
  """The purchasing crons' own session is the test's."""

  class SessionContext:
    async def __aenter__(self) -> AsyncSession:
      return session

    async def __aexit__(self, *_args: Any) -> None:
      return None

  monkeypatch.setattr(jobs, "AsyncSessionMaker", SessionContext)


async def set_role(session: AsyncSession, company_id: UUID, user_id: UUID, role: str) -> None:
  """The role mock: the caller's membership row in the company."""
  await session.execute(text("UPDATE company_members SET role = :r WHERE company_id = :c AND user_id = :u"), {"r": role, "c": company_id, "u": user_id})


async def fetch_row(session: AsyncSession, table: str, row_id: Any) -> dict[str, Any] | None:
  row = (await session.execute(text(f"SELECT * FROM {table} WHERE id = :id"), {"id": row_id})).mappings().one_or_none()
  return dict(row) if row is not None else None


async def count_rows(session: AsyncSession, table: str, company_id: UUID) -> int:
  return int((await session.execute(text(f"SELECT count(*) FROM {table} WHERE company_id = :c"), {"c": company_id})).scalar_one())
