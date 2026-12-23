"""Row inserters and reads shared by the asset register pg tests (assets.tests.01, assets.tests.02): the helpers each of Accounted's
tests/pg/*asset* files declared at its top, against the test's session (api.tests.fixtures.pg conventions)."""

from collections.abc import Awaitable
from datetime import date
from decimal import Decimal
from typing import Any
from uuid import UUID, uuid4

import pytest
from api.assets import service as assets
from api.bookkeeping import posting_rpc
from api.bookkeeping.journal_rpc import RpcError
from api.tests.fixtures.pg import Line, Seeded, commit_checks, insert_lines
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


async def rpc_refusal(work: Awaitable[Any], match: str | None = None) -> RpcError:
  with pytest.raises(RpcError, match=match) as raised:
    await work
  return raised.value


async def storno(
  session: AsyncSession,
  seed: Seeded,
  original_id: UUID,
  voucher_number: int,
  *,
  storno_status: str = "posted",
  mark_reversed: bool = True,
  entry_date: date = date(2026, 12, 31),
) -> UUID:
  """Mirror what reverse_entry writes: a balanced storno with reverses_id, posted (or left at `storno_status`), then
  the original flipped to 'reversed'. The TS's own transaction for the storno is a savepoint here, with the deferred
  balance checks run where its COMMIT ran them."""
  storno_id = uuid4()
  async with session.begin_nested():
    await session.execute(
      text("""
        INSERT INTO journal_entries (id, user_id, company_id, fiscal_period_id, voucher_number, voucher_series, entry_date,
                                     description, source_type, status, reverses_id)
        VALUES (:id, :u, :c, :fp, :n, 'A', :d, 'Makulering: avskrivning', 'storno', 'draft', :orig)
      """),
      {"id": storno_id, "u": seed.user_id, "c": seed.company_id, "fp": seed.fiscal_period_id, "n": voucher_number, "d": entry_date, "orig": original_id},
    )
    await session.execute(
      text("""
        INSERT INTO journal_entry_lines (journal_entry_id, account_number, debit_amount, credit_amount)
        SELECT :id, account_number, credit_amount, debit_amount FROM journal_entry_lines WHERE journal_entry_id = :orig
      """),
      {"id": storno_id, "orig": original_id},
    )
    if storno_status == "posted":
      await session.execute(text("UPDATE journal_entries SET status = 'posted' WHERE id = :id"), {"id": storno_id})
    await commit_checks(session)
  if mark_reversed:
    await session.execute(text("UPDATE journal_entries SET status = 'reversed', reversed_by_id = :s WHERE id = :id"), {"id": original_id, "s": storno_id})
  return storno_id


async def insert_building(
  session: AsyncSession,
  seed: Seeded,
  *,
  category: str = "building",
  cost: int = 1_000_000,
  life: int = 600,
  asset_account: str = "1110",
  accumulated_account: str = "1119",
  expense_account: str = "7821",
  start: date | None = None,
  opening: int = 0,
  opening_date: date | None = None,
) -> UUID:
  """asset-components' insertBuilding and asset-impairment's insertAsset: acquired 2026-01-01, a building unless said
  otherwise."""
  asset_id = uuid4()
  await session.execute(
    text("""
      INSERT INTO assets (id, user_id, company_id, name, category, acquisition_date, acquisition_cost, salvage_value,
                          useful_life_months, depreciation_method, bas_asset_account, bas_accumulated_account,
                          bas_expense_account, depreciation_start_date, opening_accumulated_depreciation,
                          opening_depreciation_date)
      VALUES (:id, :u, :c, 'Fastighet', :category, '2026-01-01', :cost, 0, :life, 'linear', :asset, :accumulated, :expense,
              :start, :opening, :opening_date)
    """),
    {
      "id": asset_id,
      "u": seed.user_id,
      "c": seed.company_id,
      "category": category,
      "cost": cost,
      "life": life,
      "asset": asset_account,
      "accumulated": accumulated_account,
      "expense": expense_account,
      "start": start,
      "opening": opening,
      "opening_date": opening_date,
    },
  )
  return asset_id


async def insert_component(
  session: AsyncSession,
  seed: Seeded,
  asset_id: UUID,
  name: str,
  cost: int,
  life: int | None,
  *,
  opening: int = 0,
  opening_date: date | None = None,
  acquired: date = date(2026, 1, 1),
  sort: int = 0,
) -> UUID:
  component_id = uuid4()
  await session.execute(
    text("""
      INSERT INTO asset_components (id, user_id, company_id, asset_id, name, cost, useful_life_months, salvage_value,
                                    acquisition_date, opening_accumulated_depreciation, opening_depreciation_date, sort_order)
      VALUES (:id, :u, :c, :a, :name, :cost, :life, 0, :acquired, :opening, :opening_date, :sort)
    """),
    {
      "id": component_id,
      "u": seed.user_id,
      "c": seed.company_id,
      "a": asset_id,
      "name": name,
      "cost": cost,
      "life": life,
      "acquired": acquired,
      "opening": opening,
      "opening_date": opening_date,
      "sort": sort,
    },
  )
  return component_id


async def insert_draft(
  session: AsyncSession,
  seed: Seeded,
  lines: list[tuple[str, int | Decimal, int | Decimal]],
  *,
  source_type: str = "system",
  entry_date: date = date(2026, 12, 31),
  fiscal_period_id: UUID | None = None,
) -> UUID:
  """A draft of (account, debit, credit) lines."""
  entry_id = uuid4()
  await session.execute(
    text("""
      INSERT INTO journal_entries (id, user_id, company_id, fiscal_period_id, voucher_number, voucher_series, entry_date,
                                   description, source_type, status)
      VALUES (:id, :u, :c, :fp, 0, 'A', :d, 'Komponenttest', :source_type, 'draft')
    """),
    {
      "id": entry_id,
      "u": seed.user_id,
      "c": seed.company_id,
      "fp": fiscal_period_id or seed.fiscal_period_id,
      "d": entry_date,
      "source_type": source_type,
    },
  )
  await insert_lines(session, entry_id, [Line(account, debit, credit) for account, debit, credit in lines])
  return entry_id


async def building_depreciation_draft(
  session: AsyncSession, seed: Seeded, amount: int, *, entry_date: date = date(2026, 12, 31), fiscal_period_id: UUID | None = None
) -> UUID:
  return await insert_draft(
    session, seed, [("7821", amount, 0), ("1119", 0, amount)], source_type="year_end", entry_date=entry_date, fiscal_period_id=fiscal_period_id
  )


async def commit_building_depreciation(
  session: AsyncSession,
  seed: Seeded,
  asset_id: UUID,
  entry_id: UUID,
  amount: int,
  components: list[dict[str, Any]] | None = None,
  *,
  opening: int = 0,
  opening_date: date | None = None,
  fiscal_period_id: UUID | None = None,
) -> list[dict[str, Any]]:
  return await assets.commit_asset_depreciation(
    session, seed.company_id, str(asset_id), str(entry_id), str(fiscal_period_id or seed.fiscal_period_id), amount, opening, opening_date, components
  )


async def replace_component(
  session: AsyncSession,
  seed: Seeded,
  asset_id: UUID,
  component_id: UUID,
  entry_id: UUID,
  on: date,
  *,
  to_date: int = 0,
  cleared: int = 0,
  new_component: dict[str, Any] | None = None,
) -> dict[str, Any]:
  """REPLACE_SQL: commit_asset_component_replacement."""
  return await posting_rpc.commit_asset_component_replacement(
    session,
    seed.company_id,
    entry_id,
    seed.fiscal_period_id,
    {
      "asset_id": str(asset_id),
      "component_id": str(component_id),
      "derecognised_at": on,
      "depreciation_to_date": to_date,
      "accumulated_cleared": cleared,
      "new_component": new_component,
    },
  )


async def refused_with(work: Awaitable[Any], code: str, message: str | None = None) -> None:
  """`rejects.toMatchObject({ code, message })` on an RPC."""
  error = await rpc_refusal(work)
  assert (error.code, error.message) == (code, error.message if message is None else message)


async def run(session: AsyncSession, sql: str, **params: Any) -> None:
  await session.execute(text(sql), params)
