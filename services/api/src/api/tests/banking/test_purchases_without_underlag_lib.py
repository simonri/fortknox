"""Port of src/lib/transactions/__tests__/purchases-without-underlag.test.ts (7): fetch_purchases_without_underlag
(api.transactions.purchases_without_underlag), against the migrated database.

The TS mocked fetchAllRows (the candidate rows) and answered the three link tables per table name. Here the
candidates are transactions rows that pass the column filter, and the links are transaction_voucher_links /
invoice_payments / supplier_invoice_payments rows (FKs off). "Skips the link-table lookups" reads the statements the
session sent. The row that "already carries a journal entry" cannot come back from the real query (it filters
journal_entry_id IS NULL), so that case runs the predicate the page trusts over the TS's row, with the query's row
filtered away as well. The clock is pinned (`now`), and the TS's `setMonth` rollover gets its own cases (not in the
TS file).
"""

from datetime import UTC, date, datetime
from decimal import Decimal
from typing import Any
from uuid import UUID, uuid4

import pytest
from api.models.user import User
from api.tests.banking.categorize_fakes import insert_row
from api.tests.banking.ingest_world import statements
from api.tests.tenancy.conftest import make_company
from api.transactions import purchases_without_underlag as module
from api.transactions.purchases_without_underlag import fetch_purchases_without_underlag, lookback_since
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

  async def link(self, table: str, tx_id: str, company: UUID | None = None) -> None:
    common = {"user_id": self.user.id, "company_id": company or self.company, "transaction_id": UUID(tx_id)}
    if table == "transaction_voucher_links":
      await insert_row(self.session, table, journal_entry_id=uuid4(), allocated_amount=-21639, **common)
    elif table == "invoice_payments":
      await insert_row(self.session, table, invoice_id=uuid4(), payment_date=date(2026, 8, 4), amount=21639, **common)
    else:
      await insert_row(self.session, table, supplier_invoice_id=uuid4(), payment_date=date(2026, 8, 4), amount=21639, **common)

  async def fetch(self, **options: Any) -> list[Any]:
    return list(await fetch_purchases_without_underlag(self.session, self.company, now=NOW, **options))


@pytest.fixture
def world(session: AsyncSession, company: UUID, user: User) -> World:
  return World(session, company, user)


@pytest.mark.asyncio
class TestFetchPurchasesWithoutUnderlag:
  async def test_returns_purchases_nothing_has_booked(self, world: World) -> None:
    tx_id = await world.tx()
    out = await world.fetch()
    assert len(out) == 1
    assert out[0]["id"] == tx_id
    assert out[0] == {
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
    }

  async def test_skips_the_link_table_lookups_when_there_is_nothing_to_check(self, session: AsyncSession, world: World) -> None:
    async with statements(session) as seen:
      assert await world.fetch() == []
    assert [s for s in seen if "FROM transaction_voucher_links" in s or "_payments" in s] == []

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

  async def test_excludes_a_row_that_already_carries_a_journal_entry(self, world: World) -> None:
    # Belt and braces: the query filters this out, but the predicate is what the page trusts and it must agree.
    je = uuid4()
    tx_id = await world.tx(journal_entry_id=je)
    assert await world.fetch() == []
    assert module.is_transaction_booked({"id": tx_id, "journal_entry_id": str(je)}, [], []) is True

  # Not in the TS file: the column filter and the link scope.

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

  async def test_a_link_row_of_another_company_does_not_book_the_row(self, session: AsyncSession, user: User, world: World) -> None:
    tx_id = await world.tx()
    other = await make_company(session, user, name="Other AB", active=False)
    await world.link("transaction_voucher_links", tx_id, company=other)
    assert [p["id"] for p in await world.fetch()] == [tx_id]


class TestLookbackSince:
  """`new Date(); setMonth(getMonth() - n)`: V8 keeps the day of month and rolls an overflow forward."""

  def test_twelve_months_back_keeps_the_day(self) -> None:
    assert lookback_since(datetime(2026, 11, 19, 12, tzinfo=UTC), 12) == "2025-11-19"

  def test_an_overflowing_day_rolls_into_the_next_month(self) -> None:
    assert lookback_since(datetime(2026, 3, 31, tzinfo=UTC), 1) == "2026-03-03"
    assert lookback_since(datetime(2028, 2, 29, tzinfo=UTC), 12) == "2027-03-01"
    assert lookback_since(datetime(2026, 5, 31, tzinfo=UTC), 6) == "2025-12-01"

  def test_crosses_year_boundaries_both_ways(self) -> None:
    assert lookback_since(datetime(2026, 1, 15, tzinfo=UTC), 1) == "2025-12-15"
    assert lookback_since(datetime(2026, 1, 15, tzinfo=UTC), -12) == "2027-01-15"
    assert lookback_since(datetime(2026, 1, 15, tzinfo=UTC), 0) == "2026-01-15"
