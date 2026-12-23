"""Row inserters and reads shared by the asset register pg tests (assets.tests.01): the helpers each of Accounted's
tests/pg/*asset* files declared at its top, against the test's session (api.tests.fixtures.pg conventions)."""

from decimal import Decimal
from typing import Any
from uuid import UUID, uuid4

from api.assets import service as assets
from api.tests.fixtures.pg import Seeded
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession


async def insert_asset(
  session: AsyncSession,
  seed: Seeded,
  *,
  name: str = "Machine",
  disposed: bool = False,
) -> UUID:
  """asset-depreciation-atomic's insertAsset: a 100 000 kr linear machine acquired 2026-01-01 (disposed 2026-06-30
  for 0 kr when `disposed`)."""
  asset_id = uuid4()
  await session.execute(
    text("""
      INSERT INTO assets (id, user_id, company_id, name, category, acquisition_date, acquisition_cost, salvage_value,
                          useful_life_months, depreciation_method, bas_asset_account, bas_accumulated_account,
                          bas_expense_account, disposed_at, disposed_proceeds)
      VALUES (:id, :u, :c, :name, 'equipment', '2026-01-01', 100000, 0, 60, 'linear', '1220', '1229', '7832',
              CAST(CAST(:disposed_at AS text) AS date), :proceeds)
    """),
    {
      "id": asset_id,
      "u": seed.user_id,
      "c": seed.company_id,
      "name": name,
      "disposed_at": "2026-06-30" if disposed else None,
      "proceeds": 0 if disposed else None,
    },
  )
  return asset_id


async def insert_depreciation_draft(
  session: AsyncSession,
  seed: Seeded,
  *,
  amount: int = 20000,
  source_type: str = "year_end",
  balanced: bool = True,
  name: str = "Machine",
) -> UUID:
  """A balanced year_end draft, the shape commitAnnualPostings() prepares (7832 debit / 1229 credit)."""
  entry_id = uuid4()
  await session.execute(
    text("""
      INSERT INTO journal_entries (id, user_id, company_id, fiscal_period_id, voucher_number, voucher_series, entry_date,
                                   description, source_type, status)
      VALUES (:id, :u, :c, :fp, 0, 'A', '2026-12-31', :description, :source_type, 'draft')
    """),
    {
      "id": entry_id,
      "u": seed.user_id,
      "c": seed.company_id,
      "fp": seed.fiscal_period_id,
      "description": f"Planenlig avskrivning 2026: {name}",
      "source_type": source_type,
    },
  )
  await session.execute(
    text("""
      INSERT INTO journal_entry_lines (journal_entry_id, account_number, debit_amount, credit_amount)
      VALUES (:e, '7832', :debit, 0), (:e, '1229', 0, :credit)
    """),
    {"e": entry_id, "debit": amount, "credit": amount if balanced else amount - 1},
  )
  return entry_id


async def insert_unposted_schedule(session: AsyncSession, seed: Seeded, asset_id: UUID, amount: int = 20000) -> UUID:
  return (
    await session.execute(
      text("""
        INSERT INTO depreciation_schedules (user_id, company_id, asset_id, fiscal_period_id, planned_depreciation)
        VALUES (:u, :c, :a, :fp, :amount) RETURNING id
      """),
      {"u": seed.user_id, "c": seed.company_id, "a": asset_id, "fp": seed.fiscal_period_id, "amount": amount},
    )
  ).scalar_one()


async def commit_depreciation(session: AsyncSession, seed: Seeded, asset_id: UUID, entry_id: UUID, amount: int | Decimal = 20000) -> dict[str, Any]:
  """COMMIT_SQL: opening snapshot 0 / no date, an asset without a migrated opening balance. Returns the RPC's one row."""
  rows = await assets.commit_asset_depreciation(session, seed.company_id, str(asset_id), str(entry_id), str(seed.fiscal_period_id), amount, 0, None)
  return rows[0]


async def commit_with_opening(
  session: AsyncSession, seed: Seeded, asset_id: UUID, entry_id: UUID, opening_amount: int, opening_date: str | None
) -> dict[str, Any]:
  rows = await assets.commit_asset_depreciation(
    session, seed.company_id, str(asset_id), str(entry_id), str(seed.fiscal_period_id), 20000, opening_amount, opening_date
  )
  return rows[0]


async def schedule_rows(session: AsyncSession, asset_id: UUID) -> list[dict[str, Any]]:
  return [
    dict(r)
    for r in (
      await session.execute(
        text("SELECT id, journal_entry_id, posted_at, planned_depreciation FROM depreciation_schedules WHERE asset_id = :a"),
        {"a": asset_id},
      )
    )
    .mappings()
    .all()
  ]


async def schedule(session: AsyncSession, schedule_id: UUID) -> dict[str, Any]:
  return dict(
    (
      await session.execute(
        text("SELECT journal_entry_id, posted_at, planned_depreciation FROM depreciation_schedules WHERE id = :id"),
        {"id": schedule_id},
      )
    )
    .mappings()
    .one()
  )


async def entry_state(session: AsyncSession, entry_id: UUID) -> dict[str, Any] | None:
  row = (await session.execute(text("SELECT status, voucher_number FROM journal_entries WHERE id = :id"), {"id": entry_id})).mappings().one_or_none()
  return dict(row) if row is not None else None


async def asset_exists(session: AsyncSession, asset_id: UUID) -> bool:
  return (await session.execute(text("SELECT 1 FROM assets WHERE id = :id"), {"id": asset_id})).first() is not None


async def last_voucher_number(session: AsyncSession, seed: Seeded) -> int:
  number = (
    await session.execute(
      text("SELECT last_number FROM voucher_sequences WHERE company_id = :c AND fiscal_period_id = :fp AND voucher_series = 'A'"),
      {"c": seed.company_id, "fp": seed.fiscal_period_id},
    )
  ).scalar_one_or_none()
  return number or 0
