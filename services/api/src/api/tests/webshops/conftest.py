"""Shared fixtures of the webshop route and cron tests (webshops.api.01).

Accounted's tests queued Supabase answers. Here the rows are inserted and read back; the partner's API and a sync another
chunk ports are the doubles, and `client` signs in as the test user, who owns `company`."""

from collections.abc import Iterator
from typing import Any
from uuid import UUID, uuid4

import pytest
import pytest_asyncio
from api.common.cron_context import CronContext
from api.companies.branding import clear_brand_cache
from api.integrations.registry import extension_registry
from api.models.user import User
from api.tests.tenancy.conftest import make_company, new_team
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession
from structlog import get_logger

APP = "http://localhost:3000"
BRAND_HOST = "books.partner.example"


@pytest.fixture(autouse=True)
def _fresh_brand_cache() -> Iterator[None]:
  clear_brand_cache()
  yield
  clear_brand_cache()


@pytest_asyncio.fixture
async def company(session: AsyncSession, user: User) -> UUID:
  return await make_company(session, user)


def enable(monkeypatch: pytest.MonkeyPatch, *enabled: str) -> None:
  """The extensions this installation runs."""
  monkeypatch.setattr(extension_registry, "get", lambda ext_id: {"id": ext_id} if ext_id in enabled else None)


def cron_context() -> CronContext:
  return CronContext(request_id="cron_test", log=get_logger("test"))


async def insert(session: AsyncSession, table: str, **columns: Any) -> UUID:
  row_id = columns.setdefault("id", uuid4())
  await session.execute(text(f"INSERT INTO {table} ({', '.join(columns)}) VALUES ({', '.join(f':{c}' for c in columns)})"), columns)
  return row_id


async def row(session: AsyncSession, table: str, row_id: Any) -> dict[str, Any]:
  return dict((await session.execute(text(f"SELECT * FROM {table} WHERE id = :id"), {"id": row_id})).mappings().one())


async def insert_brand(session: AsyncSession, user: User, domain: str = BRAND_HOST) -> None:
  await insert(
    session,
    "brands",
    team_id=await new_team(session, user, kind="byra"),
    domain=domain,
    app_name="Partner",
    brand_color="#2563eb",
    support_email="support@partner.example",
    signup_mode="open",
  )
