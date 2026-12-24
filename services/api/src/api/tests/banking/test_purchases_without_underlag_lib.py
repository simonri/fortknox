"""Port of src/lib/receipt-hunt/__tests__/purchases-without-underlag.test.ts (2) and
purchases-without-underlag-window.test.ts (1, it.each of 2): fetch_purchases_without_underlag
(api.transactions.purchases_without_underlag), against the migrated database.

The TS asserted what the list asks of public.open_bank_rows; here the rows are real, so "is what open_bank_rows
answers" also covers the booked shapes the list used to settle itself (the deleted
src/lib/transactions/__tests__/purchases-without-underlag.test.ts), and "reads nothing else" reads the statements the
session sent. The clock is pinned (`now`).
"""

from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from typing import Any
from uuid import UUID, uuid4

import pytest
from api.models.user import User
from api.tests.banking.categorize_fakes import insert_row
from api.tests.banking.conftest import replica
from api.tests.banking.ingest_world import statements
from api.tests.ledger.conftest import insert_entry, insert_period
from api.tests.tenancy.conftest import make_company
from api.transactions.purchases_without_underlag import fetch_purchases_without_underlag
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

NOW = datetime(2026, 11, 19, 12, 0, tzinfo=UTC)


class World:
  def __init__(self, session: AsyncSession, company: UUID, user: User) -> None:
    self.session = session
    self.company = company
    self.user = user

  async def tx(self, **over: Any) -> str:
    """The TS's `tx()`: an Elgiganten purchase of -21 639 SEK on 2026-08-04."""
    values: dict[str, Any] = {
      "user_id": self.user.id,
      "company_id": self.company,
      "date": date(2026, 8, 4),
      "description": "Elgiganten",
      "merchant_name": "Elgiganten",
      "amount": Decimal(-21639),
      "currency": "SEK",
      **over,
    }
    return str(await insert_row(self.session, "transactions", **values))

  async def voucher(self) -> UUID:
    """A posted verifikat paying 21 639 SEK out of 1930."""
    period = (await self.session.execute(text("SELECT id FROM fiscal_periods WHERE company_id = :c"), {"c": self.company})).scalar()
    period = period or await insert_period(self.session, self.company, self.user.id)
    entry_id, _ = await insert_entry(self.session, self.company, self.user.id, period, [("1930", 0, 21639), ("5410", 21639, 0)])
    return entry_id

  async def link(self, table: str, tx_id: str) -> None:
    common = {"user_id": self.user.id, "company_id": self.company, "transaction_id": UUID(tx_id), "journal_entry_id": await self.voucher()}
    if table == "transaction_voucher_links":
      await insert_row(self.session, table, allocated_amount=-21639, **common)
    elif table == "invoice_payments":
      await insert_row(self.session, table, invoice_id=uuid4(), payment_date=date(2026, 8, 4), amount=21639, **common)
    else:
      await insert_row(self.session, table, supplier_invoice_id=uuid4(), payment_date=date(2026, 8, 4), amount=21639, **common)

  async def fetch(self, *, now: datetime = NOW, **options: Any) -> list[Any]:
    return list(await fetch_purchases_without_underlag(self.session, self.company, now=now, **options))


@pytest.fixture
def world(session: AsyncSession, company: UUID, user: User) -> World:
  return World(session, company, user)


@pytest.mark.asyncio
class TestFetchPurchasesWithoutUnderlag:
  async def test_is_what_open_bank_rows_answers(self, world: World) -> None:
    tx_id = await world.tx(import_source="stripe")
    assert await world.fetch() == [
      {
        "id": tx_id,
        "company_id": str(world.company),
        "date": "2026-08-04",
        "description": "Elgiganten",
        "merchant_name": "Elgiganten",
        "amount": Decimal(-21639),
        "currency": "SEK",
        "amount_sek": None,
        "exchange_rate": None,
        "journal_entry_id": None,
        "import_source": "stripe",
      }
    ]

  async def test_asks_the_view_for_outflows_with_no_document_newest_first_and_reads_nothing_else(self, session: AsyncSession, world: World) -> None:
    async with statements(session) as seen:
      assert await world.fetch() == []
    reads = [s for s in seen if "FROM" in s]
    assert len(reads) == 1
    assert "FROM open_bank_rows" in reads[0]
    # Newest first, then by id.
    ids = sorted([await world.tx(), await world.tx(), await world.tx()])
    newest = await world.tx(date=date(2026, 8, 5))
    assert [p["id"] for p in await world.fetch()] == [newest, *ids]

  # it.each: 23:30 UTC is already the next day in Stockholm, in summer (UTC+2) and in winter (UTC+1) (accounted#18).
  @pytest.mark.parametrize(
    ("instant", "since"),
    [
      (datetime(2026, 7, 1, 23, 30, tzinfo=UTC), date(2026, 4, 2)),
      (datetime(2026, 1, 15, 23, 30, tzinfo=UTC), date(2025, 10, 16)),
    ],
    ids=["summer", "winter"],
  )
  async def test_a_three_month_lookback_reads_from_the_swedish_day(self, world: World, instant: datetime, since: date) -> None:
    first = await world.tx(date=since)
    await world.tx(date=since - timedelta(days=1))
    assert [p["id"] for p in await world.fetch(now=instant, lookback_months=3)] == [first]

  # Not in the TS files at head: the booked shapes, on real rows.

  async def test_excludes_a_transaction_bulk_booked_through_a_voucher_link(self, world: World) -> None:
    # Many transactions, one verifikat: journal_entry_id stays null on every one of them, so the column filter lets
    # them all through.
    await world.link("transaction_voucher_links", await world.tx())
    assert await world.fetch() == []

  async def test_excludes_a_transaction_that_paid_a_customer_invoice(self, world: World) -> None:
    await world.link("invoice_payments", await world.tx())
    assert await world.fetch() == []

  async def test_excludes_a_transaction_that_paid_a_supplier_invoice(self, world: World) -> None:
    await world.link("supplier_invoice_payments", await world.tx())
    assert await world.fetch() == []

  async def test_keeps_the_unbooked_ones_when_only_some_of_a_batch_are_booked(self, world: World) -> None:
    a = await world.tx(date=date(2026, 8, 6))
    b = await world.tx(date=date(2026, 8, 5))
    c = await world.tx(date=date(2026, 8, 4))
    await world.link("transaction_voucher_links", b)
    assert [p["id"] for p in await world.fetch()] == [a, c]

  async def test_excludes_a_posted_booking_and_keeps_a_row_left_on_a_reversed_one(self, session: AsyncSession, world: World) -> None:
    posted, storno_left = await world.voucher(), await world.voucher()
    async with replica(session):
      await session.execute(text("UPDATE journal_entries SET status = 'reversed' WHERE id = :id"), {"id": storno_left})
    await world.tx(journal_entry_id=posted)
    stale = await world.tx(journal_entry_id=storno_left)
    assert [(p["id"], p["journal_entry_id"]) for p in await world.fetch()] == [(stale, str(storno_left))]

  async def test_the_column_filter_leaves_out_documented_ignored_private_inflows_and_old_rows(self, session: AsyncSession, user: User, world: World) -> None:
    keep_untriaged = await world.tx(date=date(2026, 8, 3))
    keep_business = await world.tx(is_business=True, date=date(2026, 8, 2), amount=Decimal("-0.01"))
    await world.tx(document_id=uuid4())
    await world.tx(is_ignored=True)
    await world.tx(is_business=False)
    await world.tx(amount=Decimal(0))
    await world.tx(amount=Decimal(500))
    await world.tx(date=date(2025, 11, 18))
    keep_edge = await world.tx(date=date(2025, 11, 19))
    other = await make_company(session, user, name="Other AB", active=False)
    await world.tx(company_id=other)
    assert [p["id"] for p in await world.fetch()] == [keep_untriaged, keep_business, keep_edge]
    # A floor turns into `amount < -floor`; the lookback is in months.
    assert [p["id"] for p in await world.fetch(min_amount_sek=1, lookback_months=6)] == [keep_untriaged]
