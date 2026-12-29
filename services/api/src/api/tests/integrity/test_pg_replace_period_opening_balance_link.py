"""Port of tests/pg/replace-period-opening-balance-link.pg.test.ts: replace_period_opening_balance_link
(api.sie.opening_balance.replacement) moves a year's IB pointer, which enforce_opening_balance_immutability lets no plain
UPDATE do."""

from datetime import date
from uuid import UUID

import pytest
from api.bookkeeping.journal_rpc import RpcError
from api.sie.opening_balance.replacement import replace_period_opening_balance_link
from api.tests.fixtures.pg import Line, Seeded, as_user, insert_draft_journal_entry, insert_posted_journal_entry, refused, seed_company
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio

IB_DAY = date(2026, 1, 1)


async def _opening_balance(session: AsyncSession, seeded: Seeded, number: int) -> UUID:
  lines = (Line("1930", debit_amount=5000), Line("2099", credit_amount=5000))
  return await insert_posted_journal_entry(
    session, seeded, voucher_number=number, source_type="opening_balance", entry_date=IB_DAY, description="Ingående balanser", lines=lines
  )


async def _year_with_ib(session: AsyncSession) -> tuple[Seeded, UUID]:
  """A year that names its IB. The first link sets the entry and the flag together, which the trigger lets through."""
  seeded = await seed_company(session)
  entry_id = await _opening_balance(session, seeded, 1)
  await session.execute(
    text("UPDATE fiscal_periods SET opening_balance_entry_id = :e, opening_balances_set = true WHERE id = :p"), {"e": entry_id, "p": seeded.fiscal_period_id}
  )
  return seeded, entry_id


async def _link(session: AsyncSession, seeded: Seeded) -> tuple[UUID, bool]:
  row = await session.execute(text("SELECT opening_balance_entry_id, opening_balances_set FROM fiscal_periods WHERE id = :p"), {"p": seeded.fiscal_period_id})
  entry_id, is_set = row.one()
  return entry_id, is_set


async def test_repoints_the_period_to_a_new_posted_ib_entry_while_opening_balances_set_is_true(session: AsyncSession) -> None:
  seeded, _ = await _year_with_ib(session)
  new_entry = await _opening_balance(session, seeded, 2)
  async with as_user(session, seeded.user_id):
    await replace_period_opening_balance_link(session, seeded.company_id, seeded.fiscal_period_id, new_entry)
  assert await _link(session, seeded) == (new_entry, True)


async def test_still_blocks_a_plain_update_of_the_link_while_set(session: AsyncSession) -> None:
  seeded, old_entry = await _year_with_ib(session)
  new_entry = await _opening_balance(session, seeded, 2)
  async with as_user(session, seeded.user_id):
    async with refused(session, "(?i)opening.balance"):
      await session.execute(text("UPDATE fiscal_periods SET opening_balance_entry_id = :e WHERE id = :p"), {"e": new_entry, "p": seeded.fiscal_period_id})
  assert await _link(session, seeded) == (old_entry, True)


async def test_rejects_a_replacement_entry_that_is_not_posted(session: AsyncSession) -> None:
  seeded, old_entry = await _year_with_ib(session)
  draft = await insert_draft_journal_entry(session, seeded, voucher_number=3, source_type="opening_balance", entry_date=IB_DAY, description="Draft IB")
  async with as_user(session, seeded.user_id):
    with pytest.raises(RpcError, match="is not a posted entry in period"):
      await replace_period_opening_balance_link(session, seeded.company_id, seeded.fiscal_period_id, draft)
  assert await _link(session, seeded) == (old_entry, True)
