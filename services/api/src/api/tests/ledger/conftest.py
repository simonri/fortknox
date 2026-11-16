"""Shared fixtures for the ledger route tests.

Accounted's route tests mocked requireAuth, getActiveCompanyId and the Supabase client, with queued results per query.
Here requests run through the real routes against the migrated database: the `client` fixture authenticates as the
test user, `company` is that user's active company, and a queued Supabase result is the row a test inserts (a queued
error is a statement the database refuses: `refuse_writes`). Owner-module stubs the routes reach are faked with their
TS behavior while they are stubs (owner_fakes).
"""

import json
from collections.abc import Sequence
from datetime import date
from decimal import Decimal
from typing import Any
from uuid import UUID, uuid4

import httpx
import pytest
import pytest_asyncio
from api.common.route_context import request_user
from api.models.user import User
from api.tests.ledger import owner_fakes
from api.tests.tenancy.conftest import make_company
from fastapi import FastAPI
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio


@pytest.fixture(autouse=True)
def _owner_fakes(monkeypatch: pytest.MonkeyPatch) -> None:
  owner_fakes.install(monkeypatch)


@pytest_asyncio.fixture
async def company(session: AsyncSession, user: User) -> UUID:
  """The test user's active company, which they own."""
  return await make_company(session, user)


async def anonymous(app: FastAPI, method: str, url: str, **kwargs: Any) -> httpx.Response:
  """A request with no signed-in user (requireAuth's 401)."""
  override = app.dependency_overrides.pop(request_user)
  try:
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as anon:
      return await anon.request(method, url, **kwargs)
  finally:
    app.dependency_overrides[request_user] = override


async def insert_account(
  session: AsyncSession,
  company_id: UUID,
  user_id: UUID,
  account_number: str,
  *,
  account_name: str | None = None,
  is_active: bool = True,
  is_system_account: bool = False,
  account_type: str | None = None,
  plan_type: str | None = "k1",
  default_vat_rate: float | None = None,
  default_vat_treatment: str | None = None,
) -> UUID:
  account_id = uuid4()
  first = account_number[0]
  default_type = {"1": "asset", "2": "liability", "3": "revenue"}.get(first, "expense")
  ty = account_type or default_type
  await session.execute(
    text("""
      INSERT INTO chart_of_accounts (
        id, user_id, company_id, account_number, account_name, account_class, account_group, account_type, normal_balance,
        plan_type, is_active, is_system_account, default_vat_rate, default_vat_treatment, sort_order
      ) VALUES (:id, :u, :c, :n, :name, :cls, :grp, :ty, :nb, :plan, :active, :system, :rate, :treatment, :sort)
    """),
    {
      "id": account_id,
      "u": user_id,
      "c": company_id,
      "n": account_number,
      "name": account_name or f"Konto {account_number}",
      "cls": int(first),
      "grp": account_number[:2],
      "ty": ty,
      "nb": "debit" if ty in ("asset", "expense") else "credit",
      "plan": plan_type,
      "active": is_active,
      "system": is_system_account,
      "rate": None if default_vat_rate is None else Decimal(str(default_vat_rate)),
      "treatment": default_vat_treatment,
      "sort": int(account_number) if account_number.isdigit() else None,
    },
  )
  return account_id


async def account_row(session: AsyncSession, company_id: UUID, account_number: str) -> Any:
  return (
    (await session.execute(text("SELECT * FROM chart_of_accounts WHERE company_id = :c AND account_number = :n"), {"c": company_id, "n": account_number}))
    .mappings()
    .one_or_none()
  )


async def insert_period(session: AsyncSession, company_id: UUID, user_id: UUID, *, start: date = date(2026, 1, 1), end: date = date(2026, 12, 31)) -> UUID:
  period_id = uuid4()
  await session.execute(
    text("INSERT INTO fiscal_periods (id, user_id, company_id, name, period_start, period_end) VALUES (:id, :u, :c, :n, :s, :e)"),
    {"id": period_id, "u": user_id, "c": company_id, "n": str(start.year), "s": start, "e": end},
  )
  return period_id


async def insert_entry(
  session: AsyncSession,
  company_id: UUID,
  user_id: UUID,
  period_id: UUID,
  lines: Sequence[tuple[str, Any, Any] | tuple[str, Any, Any, dict[str, str]]],
  *,
  entry_date: date = date(2026, 3, 1),
  status: str = "posted",
  description: str = "Verifikat",
  voucher_number: int | None = None,
  voucher_series: str = "A",
  source_type: str = "manual",
) -> tuple[UUID, list[UUID]]:
  """A journal entry with its lines, inserted as a draft and then posted (the immutability triggers' order). Lines
  are (account_number, debit, credit[, dimensions])."""
  entry_id = uuid4()
  number = voucher_number
  if number is None:
    number = (
      await session.execute(text("SELECT coalesce(max(voucher_number), 0) + 1 FROM journal_entries WHERE company_id = :c"), {"c": company_id})
    ).scalar_one()
  await session.execute(
    text("""
      INSERT INTO journal_entries (id, user_id, company_id, fiscal_period_id, entry_date, description, source_type, status, voucher_series, voucher_number)
      VALUES (:id, :u, :c, :p, :d, :desc, :source_type, 'draft', :series, :number)
    """),
    {
      "id": entry_id,
      "u": user_id,
      "c": company_id,
      "p": period_id,
      "d": entry_date,
      "desc": description,
      "series": voucher_series,
      "source_type": source_type,
      "number": 0 if status == "draft" else number,
    },
  )
  line_ids: list[UUID] = []
  for i, line in enumerate(lines):
    line_id = uuid4()
    dims = line[3] if len(line) > 3 else {}  # type: ignore[misc]
    await session.execute(
      text("""
        INSERT INTO journal_entry_lines (id, journal_entry_id, account_number, debit_amount, credit_amount, sort_order, dimensions)
        VALUES (:id, :e, :n, :d, :c, :s, CAST(:dims AS jsonb))
      """),
      {"id": line_id, "e": entry_id, "n": line[0], "d": line[1], "c": line[2], "s": i, "dims": json.dumps(dims)},
    )
    line_ids.append(line_id)
  if status != "draft":
    await session.execute(text("UPDATE journal_entries SET status = 'posted' WHERE id = :id"), {"id": entry_id})
  return entry_id, line_ids


async def insert_dimension(
  session: AsyncSession, company_id: UUID, sie_dim_no: int, name: str, *, is_system: bool = False, resets_annually: bool = True, is_active: bool = True
) -> UUID:
  dimension_id = uuid4()
  await session.execute(
    text("""
      INSERT INTO dimensions (id, company_id, sie_dim_no, name, is_system, resets_annually, is_active, sort_order)
      VALUES (:id, :c, :n, :name, :sys, :resets, :active, :sort)
    """),
    {"id": dimension_id, "c": company_id, "n": sie_dim_no, "name": name, "sys": is_system, "resets": resets_annually, "active": is_active, "sort": 100},
  )
  return dimension_id


async def insert_dimension_value(
  session: AsyncSession, company_id: UUID, dimension_id: UUID, code: str, *, name: str | None = None, is_active: bool = True
) -> UUID:
  value_id = uuid4()
  await session.execute(
    text("INSERT INTO dimension_values (id, company_id, dimension_id, code, name, is_active) VALUES (:id, :c, :d, :code, :name, :active)"),
    {"id": value_id, "c": company_id, "d": dimension_id, "code": code, "name": name or code, "active": is_active},
  )
  return value_id


async def refuse(session: AsyncSession, table: str, when: str = "BEFORE UPDATE OR INSERT OR DELETE", message: str = "boom", errcode: str | None = None) -> None:
  """Make the database refuse every write to `table` (Accounted's queued `{ error: { message } }`)."""
  using = f" USING ERRCODE = '{errcode}'" if errcode else ""
  name = f"refuse_{table}_{uuid4().hex[:8]}"
  await session.execute(
    text(f"CREATE OR REPLACE FUNCTION pg_temp.{name}() RETURNS trigger LANGUAGE plpgsql AS $$ BEGIN RAISE EXCEPTION '{message}'{using}; END $$")
  )
  await session.execute(text(f"CREATE TRIGGER {name} {when} ON {table} FOR EACH ROW EXECUTE FUNCTION pg_temp.{name}()"))
