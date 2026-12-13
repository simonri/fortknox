"""Port of tests/pg/companies-jurisdiction-currency.pg.test.ts (20261016006000_companies_jurisdiction_ledger_currency):
every company is pinned to jurisdiction 'SE' and ledger_currency 'SEK', and nothing else can be stored until a
migration widens the CHECKs.

Dropped: 'fill the rows that existed before the migration' replays Accounted's migration file over a company inserted
before it; Fortknox starts fresh with a schema-only baseline that has the columns (PLAN 1 Data, the backfill precedent
of banking.tests.03). The owner case runs under `as_user`: Fortknox has no database roles or RLS (PLAN 4.1 step 4),
and the CHECK refuses the owner as it refuses everyone.
"""

from typing import Any
from uuid import UUID, uuid4

import pytest
from api.tests.fixtures.pg import as_user, insert_company, insert_company_member, insert_user, refused
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio


async def pinned_columns(session: AsyncSession, company_id: UUID) -> dict[str, Any]:
  row = (await session.execute(text("SELECT jurisdiction, ledger_currency FROM companies WHERE id = :id"), {"id": company_id})).mappings().one()
  return dict(row)


async def sql_state(session: AsyncSession, sql: str, params: dict[str, Any]) -> str | None:
  async with refused(session) as refusal:
    await session.execute(text(sql), params)
  return refusal.sqlstate


async def test_default_a_new_company_to_se_and_sek(session: AsyncSession) -> None:
  user_id = await insert_user(session)
  company_id = await insert_company(session, user_id)
  assert await pinned_columns(session, company_id) == {"jurisdiction": "SE", "ledger_currency": "SEK"}


async def test_refuse_any_other_value_and_null_on_insert_and_update(session: AsyncSession) -> None:
  user_id = await insert_user(session)
  company_id = await insert_company(session, user_id)

  async def insert_with(column: str, value: str | None) -> str | None:
    return await sql_state(
      session,
      f"INSERT INTO companies (id, name, entity_type, created_by, {column}) VALUES (:id, 'Annat AB', 'aktiebolag', :u, :v)",
      {"id": uuid4(), "u": user_id, "v": value},
    )

  async def update_to(column: str, value: str | None) -> str | None:
    return await sql_state(session, f"UPDATE companies SET {column} = :v WHERE id = :id", {"id": company_id, "v": value})

  assert await insert_with("jurisdiction", "NO") == "23514"
  assert await insert_with("ledger_currency", "EUR") == "23514"
  assert await update_to("jurisdiction", "se") == "23514"
  assert await update_to("ledger_currency", "EUR") == "23514"
  assert await update_to("jurisdiction", None) == "23502"
  assert await update_to("ledger_currency", None) == "23502"
  assert await pinned_columns(session, company_id) == {"jurisdiction": "SE", "ledger_currency": "SEK"}


async def test_refuse_another_value_from_the_company_owner_too_and_let_the_owner_read_both(session: AsyncSession) -> None:
  owner_id = await insert_user(session)
  company_id = await insert_company(session, owner_id)
  await insert_company_member(session, company_id, owner_id, "owner")

  async with as_user(session, owner_id, company_id):
    assert await pinned_columns(session, company_id) == {"jurisdiction": "SE", "ledger_currency": "SEK"}
    state = await sql_state(session, "UPDATE companies SET jurisdiction = 'DK', ledger_currency = 'DKK' WHERE id = :id", {"id": company_id})
  assert state == "23514"
