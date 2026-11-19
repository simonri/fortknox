"""Shared fixtures for the salary route tests.

Accounted's route tests mocked requireAuth, getActiveCompanyId, requireWritePermission and a queued Supabase client.
Here requests run through the real routes against the migrated database: `client` authenticates as the test user,
`company` is that user's active company, and a queued Supabase result is the row a test inserts (a queued error is a
statement the database refuses: `refuse`). Owner-module stubs the routes reach are faked with their TS behavior.
"""

from typing import Any
from uuid import UUID, uuid4

import httpx
import pytest
import pytest_asyncio
from api.common.route_context import request_user
from api.models.user import User
from api.payment_files import service as payment_files_service
from api.salary.personnummer import encrypt_personnummer
from api.tests.ledger.owner_fakes import fake_if_stubbed
from api.tests.salary.owner_fakes import validate_swedish_account_checksum
from api.tests.tenancy.conftest import make_company
from api.tests.tenancy.owner_fakes import luhn_check_digit, luhn_validate, validate_bankgiro_number
from fastapi import FastAPI
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession


@pytest.fixture(autouse=True)
def _owner_fakes(monkeypatch: pytest.MonkeyPatch) -> None:
  # purchasing: src/lib/bankgiro/luhn.ts luhnValidate (validatePersonnummer's checksum).
  fake_if_stubbed(monkeypatch, payment_files_service, "luhn_validate", luhn_validate)
  # purchasing: luhnCheckDigit (the LB utbetalningsnummer), validateBankgiroNumber (the LB sender) and
  # lib/bankgiro/account-number.ts validateSwedishAccountChecksum (the payment file's advisory check digit).
  fake_if_stubbed(monkeypatch, payment_files_service, "luhn_check_digit", luhn_check_digit)
  fake_if_stubbed(monkeypatch, payment_files_service, "validate_bankgiro_number", validate_bankgiro_number)
  fake_if_stubbed(monkeypatch, payment_files_service, "validate_swedish_account_checksum", validate_swedish_account_checksum)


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
  """requireWritePermission's refusal: the user is a viewer of the company."""
  await session.execute(text("UPDATE company_members SET role = 'viewer' WHERE company_id = :c AND user_id = :u"), {"c": company_id, "u": user.id})


async def refuse(session: AsyncSession, table: str, when: str = "BEFORE UPDATE OR INSERT OR DELETE", message: str = "boom", errcode: str | None = None) -> None:
  """Make the database refuse every write to `table` (Accounted's queued `{ error: { code, message } }`)."""
  using = f" USING ERRCODE = '{errcode}'" if errcode else ""
  name = f"refuse_{table}_{uuid4().hex[:8]}"
  await session.execute(
    text(f"CREATE OR REPLACE FUNCTION pg_temp.{name}() RETURNS trigger LANGUAGE plpgsql AS $$ BEGIN RAISE EXCEPTION '{message}'{using}; END $$")
  )
  await session.execute(text(f"CREATE TRIGGER {name} {when} ON {table} FOR EACH ROW EXECUTE FUNCTION pg_temp.{name}()"))


async def insert_row(session: AsyncSession, table: str, values: dict[str, Any]) -> UUID:
  columns = list(values)
  return (
    await session.execute(text(f"INSERT INTO {table} ({', '.join(columns)}) VALUES ({', '.join(':' + c for c in columns)}) RETURNING id"), values)
  ).scalar_one()


async def insert_employee(session: AsyncSession, company_id: UUID, user_id: UUID, *, personnummer: str = "190203040000", **values: Any) -> UUID:
  """An employee row; the personnummer is stored encrypted unless `raw_personnummer` is given."""
  raw = values.pop("raw_personnummer", None)
  return await insert_row(
    session,
    "employees",
    {
      "company_id": company_id,
      "user_id": user_id,
      "first_name": "Anna",
      "last_name": "Andersson",
      "personnummer": raw if raw is not None else encrypt_personnummer(personnummer),
      "personnummer_last4": personnummer[-4:],
      "employment_start": _date("2026-01-01"),
      **values,
    },
  )


def _date(value: str) -> Any:
  from datetime import date

  return date.fromisoformat(value)


async def insert_run(session: AsyncSession, company_id: UUID, user_id: UUID, *, period_year: int = 2026, period_month: int = 7, **values: Any) -> UUID:
  """A salary_runs row (draft unless `status` is given)."""
  return await insert_row(
    session,
    "salary_runs",
    {
      "company_id": company_id,
      "user_id": user_id,
      "period_year": period_year,
      "period_month": period_month,
      "payment_date": _date(values.pop("payment_date", f"{period_year}-{period_month:02d}-25")),
      **values,
    },
  )


async def insert_run_employee(session: AsyncSession, company_id: UUID, run_id: UUID, employee_id: UUID, **values: Any) -> UUID:
  """A salary_run_employees row (monthly 30 000, full time unless given)."""
  return await insert_row(
    session,
    "salary_run_employees",
    {
      "salary_run_id": run_id,
      "employee_id": employee_id,
      "company_id": company_id,
      "employment_degree": 100,
      "monthly_salary": 30000,
      "salary_type": "monthly",
      **values,
    },
  )


async def insert_line_item(session: AsyncSession, company_id: UUID, run_employee_id: UUID, **values: Any) -> UUID:
  """A salary_line_items row on a run employee."""
  return await insert_row(
    session,
    "salary_line_items",
    {"salary_run_employee_id": run_employee_id, "company_id": company_id, "item_type": "other", "description": "Rad", "amount": 100, **values},
  )


async def rename_table(session: AsyncSession, table: str) -> None:
  """Make every statement on `table` fail (42P01): Accounted's queued read error."""
  await session.execute(text(f"ALTER TABLE {table} RENAME TO {table}_gone"))


async def skip_writes(session: AsyncSession, table: str, when: str = "BEFORE UPDATE") -> None:
  """A trigger that silently skips each write (the row vanished between read and write: zero rows answered)."""
  name = f"skip_{table}_{uuid4().hex[:8]}"
  await session.execute(text(f"CREATE OR REPLACE FUNCTION pg_temp.{name}() RETURNS trigger LANGUAGE plpgsql AS $$ BEGIN RETURN NULL; END $$"))
  await session.execute(text(f"CREATE TRIGGER {name} {when} ON {table} FOR EACH ROW EXECUTE FUNCTION pg_temp.{name}()"))


async def row(session: AsyncSession, table: str, row_id: UUID | str) -> dict[str, Any]:
  return dict((await session.execute(text(f"SELECT * FROM {table} WHERE id = :id"), {"id": row_id})).mappings().one())


async def count(session: AsyncSession, sql: str, **params: Any) -> int:
  return int((await session.execute(text(sql), params)).scalar_one())
