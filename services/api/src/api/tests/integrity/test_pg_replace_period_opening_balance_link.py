"""Port of tests/pg/replace-period-opening-balance-link.pg.test.ts and of its -service-actor sibling (20261018200000):
replace_period_opening_balance_link (api.sie.opening_balance.replacement) moves a year's IB pointer, which
enforce_opening_balance_immutability lets no plain UPDATE do.

The v1 door and the MCP staged correction run without a signed-in user (the TS's service role), so they name the acting user;
a signed-in caller acts as themself, whoever they name. Dropped from the sibling: the function's EXECUTE grants, its single
SQL signature and anon's refusal (PLAN 4.1 step 4: no database roles, no SQL function).
"""

from datetime import date
from uuid import UUID

import pytest
from api.bookkeeping.journal_rpc import RpcError
from api.sie.opening_balance.replacement import replace_period_opening_balance_link
from api.tests.fixtures.pg import (
  Line,
  Seeded,
  as_user,
  insert_company_member,
  insert_draft_journal_entry,
  insert_fiscal_period,
  insert_posted_journal_entry,
  insert_user,
  refused,
  seed_company,
)
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio

IB_DAY = date(2026, 1, 1)


async def _opening_balance(session: AsyncSession, seeded: Seeded, number: int, entry_date: date = IB_DAY) -> UUID:
  lines = (Line("1930", debit_amount=5000), Line("2099", credit_amount=5000))
  return await insert_posted_journal_entry(
    session, seeded, voucher_number=number, source_type="opening_balance", entry_date=entry_date, description="Ingående balanser", lines=lines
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


async def _user(session: AsyncSession, seeded: Seeded, role: str) -> UUID:
  user_id = await insert_user(session)
  await insert_company_member(session, seeded.company_id, user_id, role)
  return user_id


async def _relink(session: AsyncSession, seeded: Seeded, entry_id: UUID, user_id: UUID | None) -> None:
  await replace_period_opening_balance_link(session, seeded.company_id, seeded.fiscal_period_id, entry_id, user_id)


async def _relink_forbidden(session: AsyncSession, seeded: Seeded, entry_id: UUID, user_id: UUID | None) -> None:
  with pytest.raises(RpcError) as refusal:
    await _relink(session, seeded, entry_id, user_id)
  assert refusal.value.code == "42501"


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


class TestTheActingUser:
  async def test_a_backend_caller_relinks_for_an_owner_and_for_an_admin_it_names(self, session: AsyncSession) -> None:
    seeded, old_entry = await _year_with_ib(session)
    new_entry = await _opening_balance(session, seeded, 2)
    await _relink(session, seeded, new_entry, seeded.user_id)
    assert await _link(session, seeded) == (new_entry, True)
    await _relink(session, seeded, old_entry, await _user(session, seeded, "admin"))
    assert await _link(session, seeded) == (old_entry, True)

  async def test_a_backend_caller_is_refused_for_anyone_else_and_without_a_name(self, session: AsyncSession) -> None:
    seeded, old_entry = await _year_with_ib(session)
    new_entry = await _opening_balance(session, seeded, 2)
    for user_id in (await _user(session, seeded, "member"), await _user(session, seeded, "viewer"), await insert_user(session), None):
      await _relink_forbidden(session, seeded, new_entry, user_id)
    assert await _link(session, seeded) == (old_entry, True)

  async def test_a_signed_in_member_or_outsider_naming_the_owner_is_refused(self, session: AsyncSession) -> None:
    seeded, old_entry = await _year_with_ib(session)
    new_entry = await _opening_balance(session, seeded, 2)
    for caller in (await _user(session, seeded, "member"), await insert_user(session)):
      async with as_user(session, caller):
        await _relink_forbidden(session, seeded, new_entry, seeded.user_id)
    assert await _link(session, seeded) == (old_entry, True)

  async def test_an_owner_named_by_a_backend_caller_gets_no_draft_no_other_year_and_no_other_company(self, session: AsyncSession) -> None:
    seeded, old_entry = await _year_with_ib(session)
    draft = await insert_draft_journal_entry(session, seeded, voucher_number=3, source_type="opening_balance", entry_date=IB_DAY)
    next_year = await insert_fiscal_period(
      session, seeded.user_id, seeded.company_id, name="2027", period_start=date(2027, 1, 1), period_end=date(2027, 12, 31)
    )
    other_year = await _opening_balance(session, Seeded(seeded.user_id, seeded.company_id, next_year), 1, date(2027, 1, 1))
    _, other_company = await _year_with_ib(session)
    for entry_id in (draft, other_year, other_company):
      with pytest.raises(RpcError, match="is not a posted entry in period"):
        await _relink(session, seeded, entry_id, seeded.user_id)
    assert await _link(session, seeded) == (old_entry, True)
