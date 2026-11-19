"""Port of src/lib/transactions/__tests__/unbooked.test.ts (9): count_unbooked_bank_transactions and
fetch_anchored_transaction_ids (api.transactions.unbooked), against the migrated database.

The TS's table-routed double answered a head count, candidate ids and anchor ids; here they are transactions rows and
transaction_voucher_links / invoice_payments / supplier_invoice_payments rows (written with the FKs off). The recorded
builder calls are the statements the session sent (`statements()`), and the failing table is a read the database
refuses (failing_statement). The "one request in flight per table" case: one AsyncSession runs one statement at a
time, so it checks the chunking (ceil(450 / 200) statements per table) and that an id in the last chunk is seen.
"""

import re
from datetime import date
from typing import Any
from uuid import UUID, uuid4

import pytest
from api.models.user import User
from api.tests.banking.categorize_fakes import insert_row
from api.tests.banking.ingest_world import failing_statement, statements
from api.tests.tenancy.conftest import make_company
from api.transactions import service as banking
from api.transactions.unbooked import ANCHOR_TABLES, count_unbooked_bank_transactions, fetch_anchored_transaction_ids
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio


class World:
  def __init__(self, session: AsyncSession, company: UUID, user: User) -> None:
    self.session = session
    self.company = company
    self.user = user

  async def tx(self, *, is_business: bool | None, is_ignored: bool = False, tx_date: date = date(2026, 3, 15), company: UUID | None = None, **cols: Any) -> str:
    return str(
      await insert_row(
        self.session,
        "transactions",
        user_id=self.user.id,
        company_id=company or self.company,
        date=tx_date,
        description="Kortköp",
        amount=-100,
        currency="SEK",
        is_business=is_business,
        is_ignored=is_ignored,
        **cols,
      )
    )

  async def anchor(self, table: str, tx_id: str, company: UUID | None = None) -> None:
    common = {"user_id": self.user.id, "company_id": company or self.company, "transaction_id": UUID(tx_id)}
    if table == "transaction_voucher_links":
      await insert_row(self.session, table, journal_entry_id=uuid4(), allocated_amount=-100, **common)
    elif table == "invoice_payments":
      await insert_row(self.session, table, invoice_id=uuid4(), payment_date=date(2026, 3, 15), amount=100, **common)
    else:
      await insert_row(self.session, table, supplier_invoice_id=uuid4(), payment_date=date(2026, 3, 15), amount=100, **common)


@pytest.fixture
def world(session: AsyncSession, company: UUID, user: User) -> World:
  return World(session, company, user)


def _reads(seen: list[str], table: str) -> list[str]:
  return [s for s in seen if re.search(rf"FROM {table}\b", s)]


class TestCountUnbookedBankTransactions:
  async def test_counts_untriaged_rows_plus_triaged_business_rows_with_no_verifikat(self, session: AsyncSession, company: UUID, world: World) -> None:
    for _ in range(4):
      await world.tx(is_business=None)
    for _ in range(3):
      await world.tx(is_business=True)
    assert await count_unbooked_bank_transactions(session, company) == {"total": 7, "untriaged": 4, "business_unbooked": 3}

  async def test_does_not_count_a_business_row_anchored_through_a_voucher_link_or_a_payment_allocation(
    self, session: AsyncSession, company: UUID, user: User, world: World
  ) -> None:
    bulk = await world.tx(is_business=True)
    paid = await world.tx(is_business=True)
    supplier = await world.tx(is_business=True)
    open_ = await world.tx(is_business=True)
    await world.anchor("transaction_voucher_links", bulk)
    await world.anchor("invoice_payments", paid)
    await world.anchor("supplier_invoice_payments", supplier)
    # Defense in depth: an anchor row naming another company does not anchor this company's row.
    other = await make_company(session, user, name="Other AB", active=False)
    await world.anchor("transaction_voucher_links", open_, company=other)
    async with statements(session) as seen:
      result = await count_unbooked_bank_transactions(session, company)
    assert result == {"total": 1, "untriaged": 0, "business_unbooked": 1}
    # Every anchor lookup is scoped to the company and reads the candidates' ids.
    for table in ANCHOR_TABLES:
      reads = _reads(seen, table)
      assert len(reads) == 1, table
      assert "company_id = " in reads[0] and "transaction_id = ANY(" in reads[0], table

  async def test_excludes_ignored_rows_and_private_rows_on_both_legs(self, session: AsyncSession, company: UUID, world: World) -> None:
    await world.tx(is_business=None, is_ignored=True)
    await world.tx(is_business=True, is_ignored=True)
    # Leg 1 is is_business IS NULL, leg 2 is is_business = true: false (private) is never counted.
    await world.tx(is_business=False)
    await world.tx(is_business=False, is_ignored=True)
    assert await count_unbooked_bank_transactions(session, company) == {"total": 0, "untriaged": 0, "business_unbooked": 0}
    async with statements(session) as seen:
      await count_unbooked_bank_transactions(session, company)
    legs = _reads(seen, "transactions")
    assert len(legs) == 2
    assert all("is_ignored = false" in leg for leg in legs)
    assert "is_business IS NULL" in legs[0] and "is_business = true" in legs[1]

  async def test_applies_the_date_range_to_both_legs(self, session: AsyncSession, company: UUID, world: World) -> None:
    for is_business in (None, True):
      await world.tx(is_business=is_business, tx_date=date(2026, 2, 28))
      await world.tx(is_business=is_business, tx_date=date(2026, 3, 1))
      await world.tx(is_business=is_business, tx_date=date(2026, 3, 31))
      await world.tx(is_business=is_business, tx_date=date(2026, 4, 1))
    async with statements(session) as seen:
      result = await count_unbooked_bank_transactions(session, company, from_date="2026-03-01", to_date="2026-03-31")
    assert result == {"total": 4, "untriaged": 2, "business_unbooked": 2}
    legs = _reads(seen, "transactions")
    assert all("date >= " in leg and "date <= " in leg for leg in legs)

  async def test_reads_no_anchors_when_there_are_no_business_candidates(self, session: AsyncSession, company: UUID, world: World) -> None:
    await world.tx(is_business=None)
    await world.tx(is_business=None)
    async with statements(session) as seen:
      assert await count_unbooked_bank_transactions(session, company) == {"total": 2, "untriaged": 2, "business_unbooked": 0}
    assert _reads(seen, "transaction_voucher_links") == []

  async def test_throws_instead_of_reporting_zero_when_an_anchor_lookup_fails(self, session: AsyncSession, company: UUID, world: World) -> None:
    await world.tx(is_business=True)
    async with failing_statement(session, "FROM invoice_payments"):
      with pytest.raises(RuntimeError, match="invoice_payments anchor lookup failed"):
        await count_unbooked_bank_transactions(session, company)

  async def test_the_service_entry_point_is_the_port(self, session: AsyncSession, company: UUID, world: World) -> None:
    # The stub other modules call (period-lock guard, year-end) now answers from the database.
    await world.tx(is_business=None, tx_date=date(2026, 3, 5))
    await world.tx(is_business=True, tx_date=date(2026, 5, 5))
    assert await banking.count_unbooked_bank_transactions(session, company, from_date="2026-03-01", to_date="2026-03-31") == {
      "total": 1,
      "untriaged": 1,
      "business_unbooked": 0,
    }


class TestFetchAnchoredTransactionIds:
  async def test_returns_the_ids_anchored_in_any_of_the_three_tables_scoped_to_the_company(
    self, session: AsyncSession, company: UUID, user: User, world: World
  ) -> None:
    x = await world.tx(is_business=True)
    y = await world.tx(is_business=True)
    z = await world.tx(is_business=True)
    await world.anchor("transaction_voucher_links", x)
    await world.anchor("supplier_invoice_payments", y)
    other = await make_company(session, user, name="Other AB", active=False)
    await world.anchor("invoice_payments", z, company=other)
    async with statements(session) as seen:
      anchored = await fetch_anchored_transaction_ids(session, company, [x, y, z])
    assert sorted(anchored) == sorted([x, y])
    assert "company_id = " in _reads(seen, "invoice_payments")[0]

  async def test_keeps_at_most_one_request_in_flight_per_table_however_many_chunks(self, session: AsyncSession, company: UUID, world: World) -> None:
    # Runs on every report read (data_status): the lookups must not burst into 3 x ceil(n / 200) concurrent
    # requests from one call. One session runs one statement at a time; the chunks are ceil(450 / 200) = 3 per table.
    ids = [str(uuid4()) for _ in range(450)]
    # Every id is looked up in every table: anchors on both sides of a chunk edge and in the last chunk.
    for table, i in zip(ANCHOR_TABLES, (199, 200, 449), strict=True):
      await world.anchor(table, ids[i])
    async with statements(session) as seen:
      anchored = await fetch_anchored_transaction_ids(session, company, ids)
    for table in ANCHOR_TABLES:
      assert len(_reads(seen, table)) == 3, table
    assert len([s for s in seen if "transaction_id = ANY(" in s]) == 9
    assert anchored == {ids[199], ids[200], ids[449]}

  async def test_reads_nothing_for_an_empty_id_list(self, session: AsyncSession, company: UUID) -> None:
    async with statements(session) as seen:
      assert len(await fetch_anchored_transaction_ids(session, company, [])) == 0
    assert _reads(seen, "transaction_voucher_links") == []
