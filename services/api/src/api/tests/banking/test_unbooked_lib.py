"""Port of src/lib/transactions/__tests__/unbooked.test.ts (6): count_unbooked_bank_transactions and booked_filter
(api.transactions.unbooked), against the migrated database.

The TS's double answered two head counts on open_bank_rows; here the rows are transactions rows and the view answers. The
recorded builder calls are the statements the session sent (`statements()`), and the failing leg is a read the database
refuses (failing_statement). Which rows are open is the view's answer (tests/pg/bank-row-open-read.pg.test.ts); the shapes a
row is booked in are kept here as cases on real rows.
"""

import re
from datetime import date
from typing import Any
from uuid import UUID, uuid4

import pytest
from api.models.user import User
from api.tests.banking.categorize_fakes import insert_row, posted_entry
from api.tests.banking.conftest import replica
from api.tests.banking.ingest_world import failing_statement, statements
from api.transactions import service as banking
from api.transactions.unbooked import booked_filter, count_unbooked_bank_transactions
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio


class World:
  def __init__(self, session: AsyncSession, company: UUID, user: User) -> None:
    self.session = session
    self.company = company
    self.user = user

  async def tx(self, *, is_business: bool | None, is_ignored: bool = False, tx_date: date = date(2026, 3, 15), **cols: Any) -> str:
    return str(
      await insert_row(
        self.session,
        "transactions",
        user_id=self.user.id,
        company_id=self.company,
        date=tx_date,
        description="Kortköp",
        amount=-100,
        currency="SEK",
        is_business=is_business,
        is_ignored=is_ignored,
        **cols,
      )
    )

  async def booked(self, shape: str) -> str:
    """A triaged business row a posted verifikat books, in one of the four ways."""
    entry = await posted_entry(self.session, self.company, self.user)
    if shape == "pointer":
      return await self.tx(is_business=True, journal_entry_id=entry)
    tx_id = await self.tx(is_business=True)
    common = {"user_id": self.user.id, "company_id": self.company, "transaction_id": UUID(tx_id), "journal_entry_id": entry}
    if shape == "transaction_voucher_links":
      await insert_row(self.session, shape, allocated_amount=-100, **common)
    else:
      invoice = "invoice_id" if shape == "invoice_payments" else "supplier_invoice_id"
      await insert_row(self.session, shape, payment_date=date(2026, 3, 15), amount=100, **{invoice: uuid4()}, **common)
    return tx_id


SHAPES = ("pointer", "transaction_voucher_links", "invoice_payments", "supplier_invoice_payments")


@pytest.fixture
def world(session: AsyncSession, company: UUID, user: User) -> World:
  return World(session, company, user)


def _reads(seen: list[str]) -> list[str]:
  return [s for s in seen if re.search(r"\bFROM\b", s)]


class TestCountUnbookedBankTransactions:
  async def test_counts_untriaged_rows_plus_triaged_business_rows_with_no_verifikat(self, session: AsyncSession, company: UUID, world: World) -> None:
    for _ in range(4):
      await world.tx(is_business=None)
    for _ in range(3):
      await world.tx(is_business=True)
    assert await count_unbooked_bank_transactions(session, company) == {"total": 7, "untriaged": 4, "business_unbooked": 3}

  async def test_is_two_head_counts_on_open_bank_rows_alone_scoped_to_the_company(self, session: AsyncSession, company: UUID, world: World) -> None:
    async with statements(session) as seen:
      await count_unbooked_bank_transactions(session, company)
    reads = _reads(seen)
    assert len(reads) == 2
    assert all(read.startswith("SELECT count(*) FROM open_bank_rows WHERE company_id = ") for read in reads)

  async def test_asks_for_the_untriaged_leg_then_the_business_leg_a_private_row_is_on_neither(self, session: AsyncSession, company: UUID, world: World) -> None:
    await world.tx(is_business=False)
    async with statements(session) as seen:
      assert await count_unbooked_bank_transactions(session, company) == {"total": 0, "untriaged": 0, "business_unbooked": 0}
    untriaged, business = _reads(seen)
    assert "is_business IS NULL" in untriaged and "is_business = true" in business

  async def test_applies_the_date_range_to_both_legs(self, session: AsyncSession, company: UUID, world: World) -> None:
    for is_business in (None, True):
      await world.tx(is_business=is_business, tx_date=date(2026, 2, 28))
      await world.tx(is_business=is_business, tx_date=date(2026, 3, 1))
      await world.tx(is_business=is_business, tx_date=date(2026, 3, 31))
      await world.tx(is_business=is_business, tx_date=date(2026, 4, 1))
    result = await count_unbooked_bank_transactions(session, company, from_date="2026-03-01", to_date="2026-03-31")
    assert result == {"total": 4, "untriaged": 2, "business_unbooked": 2}

  async def test_throws_instead_of_reporting_zero_when_either_count_fails(self, session: AsyncSession, company: UUID, world: World) -> None:
    for leg, needle in (("untriaged", "is_business IS NULL"), ("business", "is_business = true")):
      async with failing_statement(session, needle):
        with pytest.raises(RuntimeError, match=f"{leg} transaction count failed: boom"):
          await count_unbooked_bank_transactions(session, company)

  @pytest.mark.parametrize("shape", SHAPES)
  async def test_a_booked_row_is_not_counted_and_is_open_again_once_its_verifikat_is_reversed(
    self, session: AsyncSession, company: UUID, world: World, shape: str
  ) -> None:
    await world.booked(shape)
    await world.tx(is_business=None, is_ignored=True)
    assert await count_unbooked_bank_transactions(session, company) == {"total": 0, "untriaged": 0, "business_unbooked": 0}
    async with replica(session):
      await session.execute(text("UPDATE journal_entries SET status = 'reversed' WHERE company_id = :c"), {"c": company})
    assert await count_unbooked_bank_transactions(session, company) == {"total": 1, "untriaged": 0, "business_unbooked": 1}

  async def test_the_service_entry_point_is_the_port(self, session: AsyncSession, company: UUID, world: World) -> None:
    await world.tx(is_business=None, tx_date=date(2026, 3, 5))
    await world.tx(is_business=True, tx_date=date(2026, 5, 5))
    assert await banking.count_unbooked_bank_transactions(session, company, from_date="2026-03-01", to_date="2026-03-31") == {
      "total": 1,
      "untriaged": 1,
      "business_unbooked": 0,
    }


class TestBookedFilter:
  async def test_booked_anchored_to_a_verifikat_in_any_of_the_four_ways(self, session: AsyncSession, company: UUID, world: World) -> None:
    booked = {await world.booked(shape) for shape in SHAPES}
    await world.tx(is_business=True)
    rows = await session.execute(text(f"SELECT t.id FROM transactions t WHERE t.company_id = :c AND {booked_filter('t')}"), {"c": company})
    assert {str(row.id) for row in rows} == booked
