"""Port of tests/pg/bulk-book-link-bank-leg-room.pg.test.ts (10 cases): bulk_book_transactions linking bank rows to a
posted verifikat (20261021001900):

- the rows must fit in what other bank rows leave of the verifikat's bank leg, per ledger and in their direction
  (GitHub #3507, the rule of voucher_bank_leg.py), else VOUCHER_BANK_LEG_CONSUMED and nothing is written;
- every linked row records reconciliation_method 'manual' (PH 194), so koppla-bort can undo the link, except a row put
  back on the verifikat booked from it.
"""

from dataclasses import dataclass
from datetime import date
from decimal import Decimal
from typing import Any
from uuid import UUID

import pytest
import pytest_asyncio
from api.tests.banking.pg_world import rows, subset
from api.tests.fixtures.pg import (
  Line,
  Seeded,
  as_user,
  insert_cash_account,
  insert_posted_bank_journal_entry,
  insert_posted_journal_entry,
  insert_transaction,
  seed_company,
)
from api.transactions.bulk_book import bulk_book_transactions_rpc
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio

DATE = date(2026, 6, 5)
NEXT_MONTH = date(2026, 7, 3)

CHART = [
  ("1930", "Företagskonto", 1, "asset", "debit"),
  ("3001", "Försäljning inom Sverige 25%", 3, "revenue", "credit"),
  ("5010", "Lokalhyra", 5, "expense", "debit"),
  ("6570", "Bankkostnader", 6, "expense", "debit"),
]


@dataclass(frozen=True, slots=True)
class Tenant:
  session: AsyncSession
  seeded: Seeded
  bank: UUID

  async def row(self, amount: str | int, on: date = DATE, journal_entry_id: UUID | None = None) -> UUID:
    s = self.seeded
    return await insert_transaction(
      self.session,
      s.company_id,
      s.user_id,
      amount=Decimal(amount),
      transaction_date=on,
      cash_account_id=self.bank,
      journal_entry_id=journal_entry_id,
    )

  async def rent_voucher(self, amount: int) -> UUID:
    """Rent paid out of 1930: debit 5010, credit 1930."""
    lines = [Line("5010", debit_amount=amount), Line("1930", credit_amount=amount)]
    return await insert_posted_journal_entry(self.session, self.seeded, voucher_number=1, entry_date=DATE, description="Hyra juni", lines=lines)

  async def day_voucher(self, money_in: int, money_out: int) -> UUID:
    """A day booked as one verifikat that moves 1930 both ways: sales in (debit) and a fee out (credit)."""
    lines = [Line("1930", debit_amount=money_in), Line("3001", credit_amount=money_in)]
    if money_out > 0:
      lines += [Line("6570", debit_amount=money_out), Line("1930", credit_amount=money_out)]
    return await insert_posted_journal_entry(self.session, self.seeded, voucher_number=2, entry_date=DATE, description="Dagskassa", lines=lines)

  async def slice(self, transaction_id: UUID, journal_entry_id: UUID, amount: int) -> None:
    """A bank_line slice of another row on the verifikat (a 1:N split)."""
    await self.session.execute(
      text("""INSERT INTO transaction_voucher_links (user_id, company_id, transaction_id, journal_entry_id, allocated_amount, role)
              VALUES (:u, :c, :t, :e, :a, 'bank_line')"""),
      {"u": self.seeded.user_id, "c": self.seeded.company_id, "t": transaction_id, "e": journal_entry_id, "a": amount},
    )

  async def link(self, txs: list[UUID], voucher: UUID) -> dict[str, Any]:
    async with as_user(self.session, self.seeded.user_id):
      return await bulk_book_transactions_rpc(self.session, txs, voucher, None, self.seeded.company_id)

  async def linked(self, voucher: UUID) -> set[UUID]:
    found = await rows(self.session, "SELECT transaction_id FROM transaction_voucher_links WHERE journal_entry_id = :e AND role = 'bank_line'", e=voucher)
    return {r["transaction_id"] for r in found}

  async def states(self, txs: list[UUID]) -> list[dict[str, Any]]:
    return await rows(self.session, "SELECT journal_entry_id, reconciliation_method, is_business FROM transactions WHERE id = ANY(:ids)", ids=txs)


@pytest_asyncio.fixture
async def tenant(session: AsyncSession) -> Tenant:
  s = await seed_company(session)
  for number, name, cls, account_type, normal in CHART:
    await session.execute(
      text("""INSERT INTO chart_of_accounts (user_id, company_id, account_number, account_name, account_class, account_type, normal_balance, is_active)
              VALUES (:u, :c, :n, :name, :cls, :t, :nb, true)"""),
      {"u": s.user_id, "c": s.company_id, "n": number, "name": name, "cls": cls, "t": account_type, "nb": normal},
    )
  return Tenant(session, s, await insert_cash_account(session, s.company_id, "1930"))


def consumed(**details: int | str) -> dict[str, Any]:
  return {"ok": False, "code": "VOUCHER_BANK_LEG_CONSUMED", "details": details}


def linked(count: int, tx_sum: int) -> dict[str, Any]:
  return {"ok": True, "mode": "link_existing", "linked_tx_count": count, "tx_sum": tx_sum}


class TestRoomOnTheVerifikatBankLeg:
  async def test_links_rows_that_together_fit_a_free_leg_as_before(self, tenant: Tenant) -> None:
    voucher = await tenant.day_voucher(500, 0)
    swish = [await tenant.row(100), await tenant.row(250), await tenant.row(150)]

    result = await tenant.link(swish, voucher)

    assert subset(result, linked(3, 500)), result
    assert await tenant.linked(voucher) == set(swish)

  async def test_refuses_rows_summing_to_a_leg_another_row_already_settled_and_writes_nothing(self, tenant: Tenant) -> None:
    voucher = await tenant.rent_voucher(2800)
    await tenant.row(-2800, journal_entry_id=voucher)
    # Next month's rent, split in two transfers: its own affärshändelse.
    following = [await tenant.row(-1400, NEXT_MONTH), await tenant.row(-1400, NEXT_MONTH)]

    result = await tenant.link(following, voucher)

    expected = consumed(voucher_series="A", voucher_number=1, account="1930", tx_sum=-2800, booked=-2800, held=-2800, remaining=0)
    assert subset(result, expected), result
    assert str(result["details"]["journal_entry_id"]) == str(voucher)
    assert await tenant.linked(voucher) == set()
    assert await tenant.states(following) == [{"journal_entry_id": None, "reconciliation_method": None, "is_business": None}] * 2

  async def test_refuses_one_row_of_the_same_amount_on_a_settled_leg_the_second_monthly_payment(self, tenant: Tenant) -> None:
    voucher = await tenant.rent_voucher(2800)
    await tenant.row(-2800, journal_entry_id=voucher)

    result = await tenant.link([await tenant.row(-2800, NEXT_MONTH)], voucher)

    assert subset(result, consumed(held=-2800, remaining=0)), result

  async def test_counts_a_slice_of_another_row_as_held_and_a_row_anchored_both_ways_once(self, tenant: Tenant) -> None:
    # In 1000, out 400: the bank net a link must match is 600.
    voucher = await tenant.day_voucher(1000, 400)
    await tenant.slice(await tenant.row(700), voucher, 400)
    # And a row holds 300 more by its pointer, anchored by a slice too.
    await tenant.slice(await tenant.row(300, journal_entry_id=voucher), voucher, 300)

    result = await tenant.link([await tenant.row(350), await tenant.row(250)], voucher)

    # 1000 booked in, 700 held (not 1000: the pointer row counts once), 300 left for 600.
    assert subset(result, consumed(tx_sum=600, booked=1000, held=700, remaining=300)), result

  async def test_links_rows_that_fit_what_a_partly_held_leg_has_left(self, tenant: Tenant) -> None:
    voucher = await tenant.day_voucher(1000, 400)
    await tenant.row(400, journal_entry_id=voucher)
    batch = [await tenant.row(350), await tenant.row(250)]

    result = await tenant.link(batch, voucher)

    assert subset(result, linked(2, 600)), result
    assert await tenant.linked(voucher) == set(batch)

  async def test_counts_the_room_per_direction_rows_out_do_not_take_room_from_rows_in(self, tenant: Tenant) -> None:
    voucher = await tenant.day_voucher(1000, 400)
    # The fee row already holds the money out.
    await tenant.row(-400, journal_entry_id=voucher)

    result = await tenant.link([await tenant.row(600)], voucher)

    assert subset(result, linked(1, 600)), result

  async def test_lets_a_lone_earlier_row_off_by_an_oresavrundning_leave_the_batch_its_room_within_one_ore(self, tenant: Tenant) -> None:
    voucher = await tenant.day_voucher(1000, 400)
    # A lone row linked first, one öre above the 400 it settles.
    await tenant.row("400.01", journal_entry_id=voucher)

    result = await tenant.link([await tenant.row(600)], voucher)

    # 1000 - 400.01 = 599.99 left: 600 fits within the one-öre tolerance.
    assert subset(result, linked(1, 600)), result


class TestEveryLinkedRowRecordsItsMethod:
  async def test_records_manual_on_each_row_of_a_multi_row_link_which_carries_no_pointer(self, tenant: Tenant) -> None:
    voucher = await tenant.day_voucher(500, 0)
    swish = [await tenant.row(100), await tenant.row(400)]

    assert subset(await tenant.link(swish, voucher), linked(2, 500))

    assert await tenant.states(swish) == [{"journal_entry_id": None, "reconciliation_method": "manual", "is_business": True}] * 2

  async def test_records_manual_on_a_one_row_link_as_before(self, tenant: Tenant) -> None:
    voucher = await tenant.rent_voucher(2800)
    rent = await tenant.row(-2800)

    assert subset(await tenant.link([rent], voucher), linked(1, -2800))

    assert await tenant.states([rent]) == [{"journal_entry_id": voucher, "reconciliation_method": "manual", "is_business": True}]

  async def test_records_no_method_for_a_row_put_back_on_the_verifikat_booked_from_it(self, tenant: Tenant) -> None:
    rent = await tenant.row(-2800)
    voucher = await insert_posted_bank_journal_entry(
      tenant.session,
      tenant.seeded,
      transaction_id=rent,
      entry_date=DATE,
      voucher_number=3,
      description="Hyra juni",
      lines=[Line("5010", debit_amount=2800), Line("1930", credit_amount=2800)],
    )

    assert subset(await tenant.link([rent], voucher), linked(1, -2800))

    assert await tenant.states([rent]) == [{"journal_entry_id": voucher, "reconciliation_method": None, "is_business": True}]
