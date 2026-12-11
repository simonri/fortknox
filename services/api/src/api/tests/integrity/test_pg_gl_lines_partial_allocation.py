"""Port of tests/pg/gl-lines-partial-allocation.pg.test.ts (migration 20261006121002_gl_lines_partially_allocated_remaining):
a verifikat that 1:N bank_line slices settle only in part stays among the unmatched ledger lines of both GL RPCs,
carrying remaining_amount (its net on the account minus the slices); a fully allocated one drops out, and junction
shapes the rule does not cover keep the old behaviour.

get_unlinked_gl_lines is ported at the pin (api.common.gl_lines), so those halves run. get_account_gl_lines_for_matching
(api.reconciliation.gl_lines) is still at its 20260923150000 body, without remaining_amount: the first case's candidate
half is a twin test with the same scenario, behind the pin until reconciliation's delta brings
function:get_account_gl_lines_for_matching to it. The other cases' candidate halves already hold and run in place.
"""

from collections.abc import Sequence
from datetime import date
from decimal import Decimal
from uuid import UUID, uuid4

import pytest
from api.common.gl_lines import get_unlinked_gl_lines
from api.reconciliation.service import get_account_gl_lines_for_matching
from api.tests.fixtures.pg import Line, Seeded, insert_cash_account, insert_posted_journal_entry, insert_transaction, seed_company, step
from api.tests.port_manifest import behind_pin
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio

MATCHING_AT_PIN = behind_pin("db_objects", "function:get_account_gl_lines_for_matching", "get_account_gl_lines_for_matching returns remaining_amount")

JUNE_1 = date(2026, 6, 1)


async def slice_(session: AsyncSession, s: Seeded, transaction_id: UUID, journal_entry_id: UUID, amount: int, role: str = "bank_line") -> None:
  await step(
    session,
    text("""
      INSERT INTO transaction_voucher_links (id, company_id, user_id, transaction_id, journal_entry_id, allocated_amount, role)
      VALUES (:id, :c, :u, :t, :je, :a, :role)
    """),
    {"id": uuid4(), "c": s.company_id, "u": s.user_id, "t": transaction_id, "je": journal_entry_id, "a": amount, "role": role},
  )


class Vouchers:
  def __init__(self, session: AsyncSession, s: Seeded) -> None:
    self.session = session
    self.s = s
    self.next_number = 1

  async def bank_out(self, amount: int, description: str, lines: Sequence[Line] | None = None) -> UUID:
    number = self.next_number
    self.next_number += 1
    return await insert_posted_journal_entry(
      self.session,
      self.s,
      voucher_number=number,
      entry_date=JUNE_1,
      description=description,
      lines=lines or (Line("2440", debit_amount=amount), Line("1930", credit_amount=amount)),
    )


def remaining(value: Decimal | None) -> Decimal | None:
  return None if value is None else Decimal(value)


async def unlinked(session: AsyncSession, company_id: UUID) -> dict[UUID, Decimal | None]:
  return {row.journal_entry_id: remaining(row.remaining_amount) for row in await get_unlinked_gl_lines(session, company_id, "1930", None, None)}


async def candidates(session: AsyncSession, company_id: UUID, include_matched: bool) -> dict[UUID, Decimal | None]:
  rows = await get_account_gl_lines_for_matching(session, company_id, "1930", None, None, include_matched=include_matched)
  return {UUID(str(row["journal_entry_id"])): remaining(row.get("remaining_amount")) for row in rows}


async def partial_and_full(session: AsyncSession) -> tuple[Seeded, UUID, UUID, UUID]:
  s = await seed_company(session)
  cash_account_id = await insert_cash_account(session, s.company_id, "1930")
  vouchers = Vouchers(session, s)
  partial = await vouchers.bank_out(300, "Delvis kopplad")
  full = await vouchers.bank_out(400, "Helt kopplad")
  untouched = await vouchers.bank_out(45, "Utan koppling")
  tx_id = await insert_transaction(session, s.company_id, s.user_id, amount=-500, transaction_date=JUNE_1, cash_account_id=cash_account_id)
  await slice_(session, s, tx_id, partial, -100)
  await slice_(session, s, tx_id, full, -400)
  return s, partial, full, untouched


async def residual_row(session: AsyncSession) -> tuple[Seeded, UUID]:
  s = await seed_company(session)
  cash_account_id = await insert_cash_account(session, s.company_id, "1930")
  residual = await Vouchers(session, s).bank_out(50, "Restbelopp")
  tx_id = await insert_transaction(session, s.company_id, s.user_id, amount=-10, transaction_date=JUNE_1, cash_account_id=cash_account_id)
  await slice_(session, s, tx_id, residual, -10, "other")
  return s, residual


async def transfer_leg(session: AsyncSession) -> tuple[Seeded, UUID]:
  s = await seed_company(session)
  await insert_cash_account(session, s.company_id, "1930")
  savings_id = await insert_cash_account(session, s.company_id, "1931")
  # 70 moved from 1930 to 1931; only the 1931 side is linked, as a slice.
  transfer = await Vouchers(session, s).bank_out(70, "Överföring", (Line("1931", debit_amount=70), Line("1930", credit_amount=70)))
  tx_id = await insert_transaction(session, s.company_id, s.user_id, amount=70, transaction_date=JUNE_1, cash_account_id=savings_id)
  await slice_(session, s, tx_id, transfer, 70)
  return s, transfer


async def pointer_beside_slice(session: AsyncSession) -> tuple[Seeded, UUID]:
  s = await seed_company(session)
  cash_account_id = await insert_cash_account(session, s.company_id, "1930")
  entry = await Vouchers(session, s).bank_out(300, "Två betalningar")
  first = await insert_transaction(session, s.company_id, s.user_id, amount=-100, transaction_date=JUNE_1, cash_account_id=cash_account_id)
  await slice_(session, s, first, entry, -100)
  await insert_transaction(
    session, s.company_id, s.user_id, amount=-200, transaction_date=date(2026, 6, 2), cash_account_id=cash_account_id, journal_entry_id=entry
  )
  return s, entry


class TestPartiallyAllocatedVerifikat:
  async def test_lists_the_200_left_of_a_300_verifikat_a_100_slice_settles_and_drops_the_fully_sliced_one(self, session: AsyncSession) -> None:
    s, partial, full, untouched = await partial_and_full(session)
    rows = await unlinked(session, s.company_id)
    assert rows.get(partial) == Decimal(-200)
    assert full not in rows
    # A verifikat with no junction row: its lines are the open amount.
    assert untouched in rows
    assert rows[untouched] is None

  @MATCHING_AT_PIN
  async def test_lists_the_200_left_among_the_matching_candidates(self, session: AsyncSession) -> None:
    s, partial, full, untouched = await partial_and_full(session)
    open_ = await candidates(session, s.company_id, False)
    assert open_.get(partial) == Decimal(-200)
    assert full not in open_
    assert open_.get(untouched) is None

    # With matched vouchers included, the fully sliced one reports nothing left.
    all_ = await candidates(session, s.company_id, True)
    assert all_.get(full) == Decimal(0)
    assert all_.get(partial) == Decimal(-200)

  async def test_keeps_a_residual_or_clearing_junction_row_meaning_settled_as_before(self, session: AsyncSession) -> None:
    s, residual = await residual_row(session)
    assert residual not in await unlinked(session, s.company_id)
    assert residual not in await candidates(session, s.company_id, False)

  async def test_does_not_net_a_slice_on_another_cash_account_against_this_account(self, session: AsyncSession) -> None:
    s, transfer = await transfer_leg(session)
    # The unsettled 1930 leg surfaces (#1026), with no remainder computed from another account's slice.
    unsettled = await unlinked(session, s.company_id)
    assert transfer in unsettled
    assert unsettled[transfer] is None
    # For the matcher's list since 20261129103517: the second leg of a transfer.
    open_ = await candidates(session, s.company_id, False)
    assert transfer in open_
    assert open_[transfer] is None

  async def test_treats_a_pointer_link_as_fully_settled_even_beside_a_partial_slice(self, session: AsyncSession) -> None:
    s, entry = await pointer_beside_slice(session)
    assert entry not in await unlinked(session, s.company_id)
    assert entry not in await candidates(session, s.company_id, False)
