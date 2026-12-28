"""Port of tests/pg/quote-partial-invoicing.pg.test.ts (7 cases, migration 20261015120000, crm#1196): a quote can be
invoiced in parts. invoices_converted_source_guard replaces the unique index idx_invoices_one_live_conversion: a quote may
have several live converted invoices as long as together they bill at most its net (subtotal), a proforma keeps one live
conversion, and concurrent conversions serialize on the source row.

The concurrent case needs two transactions that really commit, so it runs on a scratch database of its own.
"""

import asyncio
from collections.abc import AsyncIterator, Iterator
from datetime import date
from decimal import Decimal
from typing import Literal
from uuid import UUID, uuid4

import pytest
import pytest_asyncio
from api.common.db.postgres import create_async_engine
from api.tests.assets.test_pg_asset_depreciation_atomic import backend_pid, guarded, wait_until_blocked_on_lock
from api.tests.fixtures.pg import Seeded, refused, scalar, seed_company, step
from api.tests.fixtures.scratch import scratch_database
from api.tests.invoicing.test_pg_quote_source_conversion_guards import insert_customer, insert_order, set_quote_status
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession

pytestmark = pytest.mark.asyncio

_CONVERTED_INSERT = """
  INSERT INTO invoices (id, user_id, company_id, customer_id, invoice_number, document_type, invoice_date, due_date, currency,
    subtotal, vat_amount, total, vat_treatment, vat_rate, moms_ruta, status, converted_from_id)
  VALUES (:id, :u, :c, :cu, NULL, 'invoice', '2026-09-01', '2026-10-01', 'SEK', CAST(:net AS numeric), CAST(:net AS numeric) * 0.25,
    CAST(:net AS numeric) * 1.25, 'standard_25', 25, '10', 'draft', :src)
"""


class Source:
  """An accepted quote or a proforma of `net` kronor, and the invoices converted from it."""

  def __init__(self, session: AsyncSession, seeded: Seeded, customer: UUID, source_id: UUID) -> None:
    self.session, self.seeded, self.customer, self.id = session, seeded, customer, source_id

  async def convert(self, net: str, session: AsyncSession | None = None) -> UUID:
    invoice_id = uuid4()
    await (session or self.session).execute(
      text(_CONVERTED_INSERT),
      {"id": invoice_id, "u": self.seeded.user_id, "c": self.seeded.company_id, "cu": self.customer, "net": Decimal(net), "src": self.id},
    )
    return invoice_id

  async def set_status(self, invoice_id: UUID, status: str) -> None:
    await step(self.session, text("UPDATE invoices SET status = :s WHERE id = :i"), {"s": status, "i": invoice_id})


async def seed_source(session: AsyncSession, document_type: Literal["quote", "proforma"], net: str) -> Source:
  s = await seed_company(session)
  customer = await insert_customer(session, s.company_id, s.user_id)
  source_id = uuid4()
  quote = document_type == "quote"
  await session.execute(
    text("""
      INSERT INTO invoices (id, user_id, company_id, customer_id, invoice_number, document_type, invoice_date, due_date, valid_until,
        quote_status, currency, subtotal, vat_amount, total, vat_treatment, vat_rate, moms_ruta, status)
      VALUES (:id, :u, :c, :cu, :n, :t, '2026-06-01', '2026-07-01', :valid, :qs, 'SEK', CAST(:net AS numeric),
        CAST(:net AS numeric) * 0.25, CAST(:net AS numeric) * 1.25, 'standard_25', 25, '10', 'sent')
    """),
    {
      "id": source_id,
      "u": s.user_id,
      "c": s.company_id,
      "cu": customer,
      "n": "OF-012" if quote else "P-005",
      "t": document_type,
      "valid": date(2026, 7, 1) if quote else None,
      "qs": "accepted" if quote else None,
      "net": Decimal(net),
    },
  )
  return Source(session, s, customer, source_id)


async def invoiced(session: AsyncSession, source_id: UUID) -> tuple[int, Decimal]:
  """How many live invoices were converted from the source, and what they bill together."""
  row = await session.execute(text("SELECT count(*), sum(subtotal) FROM invoices WHERE converted_from_id = :s AND status <> 'cancelled'"), {"s": source_id})
  count, net = row.one()
  return count, net


class TestQuotePartialInvoicingGuard:
  async def test_drops_the_one_live_conversion_unique_index_and_keeps_the_plain_lookup_index(self, session: AsyncSession) -> None:
    names = (
      await session.execute(
        text("SELECT indexname FROM pg_indexes WHERE schemaname = 'public' AND tablename = 'invoices' AND indexdef ILIKE '%converted_from_id%'")
      )
    ).scalars()
    assert set(names) == {"idx_invoices_converted_from_id"}

  async def test_lets_a_quote_be_invoiced_in_two_halves_then_refuses_a_third_invoice_until_a_half_is_cancelled(self, session: AsyncSession) -> None:
    quote = await seed_source(session, "quote", "25000")
    first = await quote.convert("12500")
    await quote.convert("12500")
    async with refused(session, "INVOICE_QUOTE_ALREADY_INVOICED"):
      await quote.convert("1")

    # A cancelled part counts for nothing: its half can be invoiced again.
    await quote.set_status(first, "cancelled")
    assert await quote.convert("12500")

  async def test_refuses_a_part_that_would_bill_more_than_what_remains_to_the_ore(self, session: AsyncSession) -> None:
    quote = await seed_source(session, "quote", "100.01")
    await quote.convert("30")
    await quote.convert("30")
    async with refused(session, "INVOICE_QUOTE_PART_OUT_OF_RANGE"):
      await quote.convert("40.02")
    assert await quote.convert("40.01")
    assert await invoiced(session, quote.id) == (3, Decimal("100.01"))

  async def test_checks_a_cancelled_part_that_is_reopened_like_a_new_one(self, session: AsyncSession) -> None:
    quote = await seed_source(session, "quote", "1000")
    cancelled = await quote.convert("600")
    await quote.set_status(cancelled, "cancelled")
    await quote.convert("600")
    async with refused(session, "INVOICE_QUOTE_PART_OUT_OF_RANGE"):
      await quote.set_status(cancelled, "draft")

  async def test_keeps_a_proforma_at_one_live_converted_invoice(self, session: AsyncSession) -> None:
    proforma = await seed_source(session, "proforma", "1000")
    first = await proforma.convert("500")
    async with refused(session, "INVOICE_CONVERT_SOURCE_CHANGED"):
      await proforma.convert("500")
    await proforma.set_status(first, "cancelled")
    assert await proforma.convert("1000")

  async def test_still_locks_the_quote_decision_while_a_part_lives_and_still_refuses_a_kundorder(self, session: AsyncSession) -> None:
    quote = await seed_source(session, "quote", "25000")
    await quote.convert("12500")
    async with refused(session, "INVOICE_QUOTE_ALREADY_INVOICED"):
      await set_quote_status(session, quote.id, "declined")
    async with refused(session, "INVOICE_QUOTE_ALREADY_INVOICED"):
      await insert_order(session, quote.seeded.company_id, quote.seeded.user_id, quote.customer, quote.id)


@pytest.fixture(scope="module")
def scratch_url(worker_id: str) -> Iterator[str]:
  with scratch_database(worker_id, "quote_partial") as url:
    yield url


@pytest_asyncio.fixture
async def engine(scratch_url: str) -> AsyncIterator[AsyncEngine]:
  eng = create_async_engine(dsn=scratch_url, application_name="test_quote_partial_invoicing", pool_size=4, pool_recycle=-1)
  try:
    yield eng
  finally:
    await eng.dispose()


async def test_serializes_two_concurrent_conversions_of_the_rest_so_only_one_lands(engine: AsyncEngine) -> None:
  async with AsyncSession(engine, expire_on_commit=False) as seed:
    quote = await seed_source(seed, "quote", "25000")
    await quote.convert("12500")
    await seed.commit()

  async with AsyncSession(engine) as a, AsyncSession(engine) as b:
    await guarded(b)
    # A takes the quote row lock and bills the remaining half.
    await quote.convert("12500", a)
    # B, which read the same "12 500 left", queues behind A's lock.
    pid = await backend_pid(b)
    pending = asyncio.create_task(quote.convert("12500", b))
    await wait_until_blocked_on_lock(engine, pid)

    await a.commit()
    with pytest.raises(DBAPIError, match="INVOICE_QUOTE_ALREADY_INVOICED"):
      await pending
    await b.rollback()

  async with AsyncSession(engine) as check:
    assert await invoiced(check, quote.id) == (2, Decimal(25000))
    assert await scalar(check, "SELECT count(*) FROM invoices WHERE converted_from_id = :s", s=quote.id) == 2
