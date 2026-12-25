"""Shared fixtures for the deadline tests (tax.api.01). Accounted's tests mocked the Supabase client and asserted the
query it was sent; here the same cases run against the migrated database, on a clock the test sets."""

import json
import sys
from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from typing import Any
from uuid import UUID

import pytest
import pytest_asyncio
from api.common import dates
from api.models.user import User
from api.tax import deadline_generator
from api.tests.tax.deadline_generator_world import Books, World
from api.tests.tenancy.conftest import make_company
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

NOW = "2026-11-17T10:00:00Z"


class Clock:
  """The Swedish calendar day every api module reads; `at` moves it."""

  def __init__(self, monkeypatch: pytest.MonkeyPatch) -> None:
    self._monkeypatch = monkeypatch
    self._original = dates.today_iso_stockholm
    self.at(NOW)

  def at(self, instant: str) -> None:
    now = datetime.fromisoformat(instant.replace("Z", "+00:00"))
    original = self._original

    def today_iso_stockholm(at: datetime | None = None) -> str:
      return original(at or now)

    current = dates.today_iso_stockholm
    for module in list(sys.modules.values()):
      if getattr(module, "__name__", "").startswith("api.") and getattr(module, "today_iso_stockholm", None) is current:
        self._monkeypatch.setattr(module, "today_iso_stockholm", today_iso_stockholm)


@pytest.fixture
def clock(monkeypatch: pytest.MonkeyPatch) -> Clock:
  return Clock(monkeypatch)


@pytest_asyncio.fixture
async def company(session: AsyncSession, user: User) -> UUID:
  """The test user's active company, which they own."""
  return await make_company(session, user)


class Database:
  """Rows of the tables the deadlines read, written with the few columns a test names."""

  def __init__(self, session: AsyncSession, user: User) -> None:
    self.session = session
    self.user = user

  async def insert(self, table: str, **values: Any) -> str:
    """One row (JSON-shaped values, cast by Postgres to each column's type); its id."""
    columns = ", ".join(values)
    row = await self.session.execute(
      text(f"INSERT INTO {table} ({columns}) SELECT {columns} FROM jsonb_populate_record(NULL::{table}, CAST(:row AS jsonb)) RETURNING to_jsonb({table}.*)"),
      {"row": json.dumps(values, default=str)},
    )
    inserted = row.scalar_one()
    return (json.loads(inserted) if isinstance(inserted, str) else inserted).get("id")

  async def settings(self, company_id: UUID, **values: Any) -> None:
    await self.insert("company_settings", company_id=company_id, user_id=self.user.id, **{"entity_type": "aktiebolag", **values})

  async def deadline(self, company_id: UUID, **values: Any) -> str:
    """A deadline the user added, unless the values say otherwise."""
    defaults = {"title": "Möte med revisorn", "due_date": "2026-12-01", "deadline_type": "other", "source": "user", "status": "upcoming"}
    defaults |= {"is_completed": False, "priority": "normal", "user_id": self.user.id}
    return await self.insert("deadlines", company_id=company_id, **{**defaults, **values})

  async def system_deadline(self, company_id: UUID, tax_type: str, period: str, due_date: str, **values: Any) -> str:
    generated = {"title": f"{tax_type} {period}", "deadline_type": "tax", "source": "system", "user_id": None, "is_auto_generated": True}
    return await self.deadline(company_id, **{**generated, "tax_deadline_type": tax_type, "tax_period": period, "due_date": due_date, **values})

  async def fiscal_period(self, company_id: UUID, start: str, end: str, name: str = "Räkenskapsår") -> str:
    return await self.insert("fiscal_periods", company_id=company_id, user_id=self.user.id, name=name, period_start=start, period_end=end)

  async def customer(self, company_id: UUID, name: str = "Kund AB") -> str:
    return await self.insert("customers", company_id=company_id, user_id=self.user.id, name=name, customer_type="swedish_business")

  async def rows(self, table: str, company_id: UUID, columns: str = "*", order: str = "id") -> list[dict[str, Any]]:
    result = await self.session.execute(text(f"SELECT {columns} FROM {table} WHERE company_id = :c ORDER BY {order}"), {"c": company_id})
    return [dict(row) for row in result.mappings()]

  async def one(self, table: str, row_id: str) -> dict[str, Any] | None:
    row = (await self.session.execute(text(f"SELECT * FROM {table} WHERE id = CAST(:id AS uuid)"), {"id": row_id})).mappings().one_or_none()
    return dict(row) if row is not None else None

  async def deadlines(self, company_id: UUID) -> dict[str, str]:
    """The generated rows as `type:period` to due date."""
    rows = await self.rows("deadlines", company_id, "tax_deadline_type, tax_period, due_date::text AS due_date", "due_date, tax_deadline_type")
    return {f"{r['tax_deadline_type']}:{r['tax_period']}": r["due_date"] for r in rows}


@pytest.fixture
def db(session: AsyncSession, user: User) -> Database:
  return Database(session, user)


@pytest.fixture
def open_session(session: AsyncSession) -> deadline_generator.SessionOpener:
  """The generator's sessions as savepoints of the test's one."""

  @asynccontextmanager
  async def opener(_company_id: str | None) -> AsyncIterator[AsyncSession]:
    async with session.begin_nested():
      yield session

  return opener


@pytest.fixture
def world(session: AsyncSession, db: Database, user: User, clock: Clock, monkeypatch: pytest.MonkeyPatch) -> World:
  return World(session, db, user, clock, monkeypatch)


@pytest.fixture
def books(monkeypatch: pytest.MonkeyPatch) -> Books:
  return Books(monkeypatch)


@pytest.fixture
def broken_statement(session: AsyncSession, monkeypatch: pytest.MonkeyPatch) -> Callable[[str], None]:
  """`broken_statement(fragment)`: every statement whose SQL holds the fragment fails in the database."""

  def install(fragment: str) -> None:
    execute = session.execute

    async def failing(statement: Any, *args: Any, **kwargs: Any) -> Any:
      if fragment in str(statement):
        return await execute(text("SELECT 1 / 0"))
      return await execute(statement, *args, **kwargs)

    monkeypatch.setattr(session, "execute", failing)

  return install


def utc(instant: str) -> datetime:
  return datetime.fromisoformat(instant.replace("Z", "+00:00")).astimezone(UTC)
