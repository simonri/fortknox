"""Port of src/lib/bokslut/assets/__tests__/asset-disposal.pg.test.ts: commit_asset_disposal (pg-real).

The TS called the SQL function directly; here it is the Python RPC that replaced it (api.bookkeeping.journal_rpc,
ported by bookkeeping.api.05), which runs in a savepoint as the function ran as one statement. The draft voucher, the
schedule row and the asset register state commit together, the register row is immutable afterwards (the kept
assets trigger), and a failing register update rolls the voucher commit back. The engine door around the RPC is
covered by api/tests/bookkeeping/test_commit_asset_disposal.py.
"""

from datetime import date
from typing import Any
from uuid import UUID, uuid4

import pytest
from api.bookkeeping import journal_rpc
from api.tests.bookkeeping.engine_api05 import seeded
from api.tests.bookkeeping.engine_fakes import fake_engine_owner_stubs
from api.tests.fixtures.pg import Line, Seeded, insert_draft_journal_entry, insert_lines
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio

ACCOUNTS = ("7832", "1229", "1930", "1220", "3973", "7973")


@pytest.fixture(autouse=True)
def _owners(monkeypatch: pytest.MonkeyPatch) -> None:
  fake_engine_owner_stubs(monkeypatch)


async def insert_asset(session: AsyncSession, s: Seeded) -> UUID:
  asset_id = uuid4()
  await session.execute(
    text("""
      INSERT INTO assets (id, user_id, company_id, name, category, acquisition_date, acquisition_cost, salvage_value,
                          useful_life_months, depreciation_method, bas_asset_account, bas_accumulated_account,
                          bas_expense_account)
      VALUES (:id, :u, :c, 'Machine', 'equipment', '2025-01-01', 100000, 0, 60, 'linear', '1220', '1229', '7832')
    """),
    {"id": asset_id, "u": s.user_id, "c": s.company_id},
  )
  return asset_id


async def insert_draft(session: AsyncSession, s: Seeded, debit_lines: list[tuple[str, int]], credit_lines: list[tuple[str, int]]) -> UUID:
  entry_id = await insert_draft_journal_entry(session, s, entry_date=date(2026, 6, 30), source_type="system", description="Asset disposal")
  await insert_lines(
    session,
    entry_id,
    (*(Line(a, debit_amount=n) for a, n in debit_lines), *(Line(a, credit_amount=n) for a, n in credit_lines)),
  )
  return entry_id


async def commit(
  session: AsyncSession, s: Seeded, asset_id: UUID, entry_id: UUID, *, disposal_type: str = "sale", current_depreciation: int = 0
) -> dict[str, Any]:
  return await journal_rpc.commit_asset_disposal(
    session,
    s.company_id,
    entry_id,
    {
      "asset_id": str(asset_id),
      "fiscal_period_id": str(s.fiscal_period_id),
      "disposal_type": disposal_type,
      "disposed_at": "2026-06-30",
      "disposed_proceeds": 80000,
      "proceeds_vat": 0,
      "vat_treatment": "exempt",
      "current_depreciation": current_depreciation,
      "jamkning_amount": 0,
      "jamkning_direction": "none",
      "jamkning_remaining_years": 4,
      "jamkning_total_years": 5,
      "jamkning_original_input_vat": 0,
      "jamkning_original_deduction_percent": 0,
      "jamkning_new_deduction_percent": 0,
    },
  )


async def entry(session: AsyncSession, entry_id: UUID) -> dict[str, Any]:
  return dict((await session.execute(text("SELECT status, voucher_number FROM journal_entries WHERE id = :e"), {"e": entry_id})).mappings().one())


async def test_posts_the_voucher_schedule_and_register_state_in_one_transaction(session: AsyncSession) -> None:
  s = await seeded(session, *ACCOUNTS)
  asset_id = await insert_asset(session, s)
  entry_id = await insert_draft(session, s, [("7832", 10_000), ("1229", 30_000), ("1930", 80_000)], [("1229", 10_000), ("1220", 100_000), ("3973", 10_000)])

  await commit(session, s, asset_id, entry_id, current_depreciation=10_000)

  e = await entry(session, entry_id)
  asset = (
    (
      await session.execute(
        text("SELECT disposed_at::text, disposal_type, disposal_journal_entry_id FROM assets WHERE id = :a"),
        {"a": asset_id},
      )
    )
    .mappings()
    .one()
  )
  schedule = (
    (
      await session.execute(
        text("SELECT planned_depreciation, journal_entry_id FROM depreciation_schedules WHERE asset_id = :a AND fiscal_period_id = :fp"),
        {"a": asset_id, "fp": s.fiscal_period_id},
      )
    )
    .mappings()
    .one()
  )

  assert e["status"] == "posted"
  assert e["voucher_number"] > 0
  assert dict(asset) == {"disposed_at": "2026-06-30", "disposal_type": "sale", "disposal_journal_entry_id": entry_id}
  assert schedule["planned_depreciation"] == 10_000
  assert schedule["journal_entry_id"] == entry_id

  with pytest.raises(Exception, match="Cannot modify financial or disposal attributes"):
    async with session.begin_nested():
      await session.execute(text("UPDATE assets SET disposed_proceeds = 1 WHERE id = :a"), {"a": asset_id})

  async with session.begin_nested():
    await session.execute(text("UPDATE assets SET notes = 'Audit note' WHERE id = :a"), {"a": asset_id})


async def test_rolls_the_voucher_commit_back_when_the_register_update_fails(session: AsyncSession) -> None:
  s = await seeded(session, *ACCOUNTS)
  asset_id = await insert_asset(session, s)
  entry_id = await insert_draft(session, s, [("1930", 80_000), ("7973", 20_000)], [("1220", 100_000)])

  with pytest.raises(journal_rpc.RpcError):
    await commit(session, s, asset_id, entry_id, disposal_type="invalid")

  assert await entry(session, entry_id) == {"status": "draft", "voucher_number": 0}
  disposed_at = (await session.execute(text("SELECT disposed_at FROM assets WHERE id = :a"), {"a": asset_id})).scalar_one()
  assert disposed_at is None
