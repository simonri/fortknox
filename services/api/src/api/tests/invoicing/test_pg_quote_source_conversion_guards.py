"""Port of tests/pg/quote-source-conversion-guards.pg.test.ts (10 cases, migrations 20260908165000 and
20260908165100, issue #2224 offert -> kundorder) on the migrated database: one live kundorder per source document, a
quote with a live converted invoice cannot get a live order and the reverse, the quote decision is locked while an
order lives, a non-active company is still guarded, and the two conversions serialize on the quote row.

`withUserContext` is `as_user` (the app.* session context). The definer-vs-RLS cases hold here without RLS: the
guards are the baseline's triggers. current_active_company_id() is gone with RLS; the active company the request
resolves is get_active_company_id. The concurrent case needs two transactions that really commit, so it runs on a
scratch database of its own.
"""

import asyncio
from collections.abc import AsyncIterator, Iterator
from datetime import date
from typing import Any
from uuid import UUID, uuid4

import pytest
import pytest_asyncio
from api.companies.active_company import get_active_company_id
from api.tests.fixtures.pg import as_user, insert_company, insert_company_member, refused, scalar, seed_company, set_active_company
from api.tests.fixtures.scratch import scratch_database
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, create_async_engine

pytestmark = pytest.mark.asyncio

_ORDER_INSERT = """
  INSERT INTO sales_orders (id, company_id, user_id, customer_id, status, order_date, source_invoice_id)
  VALUES (:id, :c, :u, :cu, :s, '2026-09-01', :src)
"""

_CONVERTED_INSERT = """
  INSERT INTO invoices (id, user_id, company_id, customer_id, invoice_number, document_type, invoice_date, due_date, currency,
    subtotal, vat_amount, total, vat_treatment, vat_rate, moms_ruta, status, converted_from_id)
  VALUES (:id, :u, :c, :cu, NULL, 'invoice', '2026-09-01', '2026-10-01', 'SEK', 1000, 250, 1250, 'standard_25', 25, '10', :s, :src)
"""


async def insert_customer(session: AsyncSession, company_id: UUID, user_id: UUID) -> UUID:
  customer_id = uuid4()
  await session.execute(
    text("INSERT INTO customers (id, user_id, company_id, name, customer_type) VALUES (:id, :u, :c, 'Testbrand AB', 'swedish_business')"),
    {"id": customer_id, "u": user_id, "c": company_id},
  )
  return customer_id


async def insert_source(session: AsyncSession, company_id: UUID, user_id: UUID, customer_id: UUID, document_type: str) -> UUID:
  source_id = uuid4()
  quote = document_type == "quote"
  await session.execute(
    text("""
      INSERT INTO invoices (id, user_id, company_id, customer_id, invoice_number, document_type, invoice_date, due_date, valid_until,
        quote_status, currency, subtotal, vat_amount, total, vat_treatment, vat_rate, moms_ruta, status)
      VALUES (:id, :u, :c, :cu, :n, :t, '2026-06-01', '2026-07-01', :valid, :qs, 'SEK', 1000, 250, 1250, 'standard_25', 25, '10', 'sent')
    """),
    {
      "id": source_id,
      "u": user_id,
      "c": company_id,
      "cu": customer_id,
      "n": "OF-001" if quote else "P-001",
      "t": document_type,
      "valid": date(2026, 7, 1) if quote else None,
      "qs": "accepted" if quote else None,
    },
  )
  return source_id


async def insert_order(session: AsyncSession, company_id: UUID, user_id: UUID, customer_id: UUID, source_id: UUID, status: str = "draft") -> UUID:
  order_id = uuid4()
  async with session.begin_nested():
    await session.execute(text(_ORDER_INSERT), {"id": order_id, "c": company_id, "u": user_id, "cu": customer_id, "s": status, "src": source_id})
  return order_id


async def insert_converted(session: AsyncSession, company_id: UUID, user_id: UUID, customer_id: UUID, source_id: UUID, status: str = "draft") -> UUID:
  invoice_id = uuid4()
  async with session.begin_nested():
    await session.execute(text(_CONVERTED_INSERT), {"id": invoice_id, "u": user_id, "c": company_id, "cu": customer_id, "s": status, "src": source_id})
  return invoice_id


async def set_order_status(session: AsyncSession, order_id: UUID, status: str) -> None:
  async with session.begin_nested():
    await session.execute(text("UPDATE sales_orders SET status = :s WHERE id = :id"), {"s": status, "id": order_id})


async def set_quote_status(session: AsyncSession, quote_id: UUID, status: str) -> None:
  async with session.begin_nested():
    await session.execute(text("UPDATE invoices SET quote_status = :s WHERE id = :id"), {"s": status, "id": quote_id})


class TestQuoteSourceConversionGuards:
  async def test_allows_one_live_kundorder_per_source_and_refuses_a_second_one_until_the_first_is_cancelled(self, session: AsyncSession) -> None:
    s = await seed_company(session)
    customer = await insert_customer(session, s.company_id, s.user_id)
    quote = await insert_source(session, s.company_id, s.user_id, customer, "quote")

    first = await insert_order(session, s.company_id, s.user_id, customer, quote)
    async with refused(session, "uq_sales_orders_one_live_per_source"):
      await insert_order(session, s.company_id, s.user_id, customer, quote)
    # A cancelled second order is not live and may point at the same source.
    await insert_order(session, s.company_id, s.user_id, customer, quote, "cancelled")

    await set_order_status(session, first, "cancelled")
    assert await insert_order(session, s.company_id, s.user_id, customer, quote)

  async def test_refuses_a_live_converted_invoice_while_a_live_kundorder_points_at_the_quote_and_frees_it_on_cancel(self, session: AsyncSession) -> None:
    s = await seed_company(session)
    customer = await insert_customer(session, s.company_id, s.user_id)
    quote = await insert_source(session, s.company_id, s.user_id, customer, "quote")
    order = await insert_order(session, s.company_id, s.user_id, customer, quote)

    async with refused(session, "INVOICE_QUOTE_ALREADY_ORDERED"):
      await insert_converted(session, s.company_id, s.user_id, customer, quote)
    # A cancelled converted invoice is not live and is allowed.
    await insert_converted(session, s.company_id, s.user_id, customer, quote, "cancelled")

    await set_order_status(session, order, "cancelled")
    assert await insert_converted(session, s.company_id, s.user_id, customer, quote)

  async def test_refuses_a_live_kundorder_insert_or_reopen_while_a_live_invoice_was_converted_from_the_quote(self, session: AsyncSession) -> None:
    s = await seed_company(session)
    customer = await insert_customer(session, s.company_id, s.user_id)
    quote = await insert_source(session, s.company_id, s.user_id, customer, "quote")
    cancelled_order = await insert_order(session, s.company_id, s.user_id, customer, quote, "cancelled")
    invoice = await insert_converted(session, s.company_id, s.user_id, customer, quote)

    async with refused(session, "INVOICE_QUOTE_ALREADY_INVOICED"):
      await insert_order(session, s.company_id, s.user_id, customer, quote)
    async with refused(session, "INVOICE_QUOTE_ALREADY_INVOICED"):
      await set_order_status(session, cancelled_order, "draft")

    await session.execute(text("UPDATE invoices SET status = 'cancelled' WHERE id = :id"), {"id": invoice})
    await set_order_status(session, cancelled_order, "draft")

  async def test_leaves_status_changes_that_do_not_make_a_row_live_alone(self, session: AsyncSession) -> None:
    s = await seed_company(session)
    customer = await insert_customer(session, s.company_id, s.user_id)
    quote = await insert_source(session, s.company_id, s.user_id, customer, "quote")
    order = await insert_order(session, s.company_id, s.user_id, customer, quote)
    # A converted invoice that slipped in before the order (cancelled now) must not block the order's own lifecycle.
    await insert_converted(session, s.company_id, s.user_id, customer, quote, "cancelled")

    await set_order_status(session, order, "confirmed")
    await set_order_status(session, order, "cancelled")
    assert await scalar(session, "SELECT status FROM sales_orders WHERE id = :id", id=order) == "cancelled"

  async def test_does_not_gate_proforma_sources(self, session: AsyncSession) -> None:
    s = await seed_company(session)
    customer = await insert_customer(session, s.company_id, s.user_id)
    proforma = await insert_source(session, s.company_id, s.user_id, customer, "proforma")

    await insert_converted(session, s.company_id, s.user_id, customer, proforma)
    assert await insert_order(session, s.company_id, s.user_id, customer, proforma)

  async def test_runs_under_a_member_session_and_the_guard_raises_its_own_code(self, session: AsyncSession) -> None:
    s = await seed_company(session)
    customer = await insert_customer(session, s.company_id, s.user_id)
    quote = await insert_source(session, s.company_id, s.user_id, customer, "quote")

    # No live invoice: a member may create the order from the quote (withUserContext rolled its transaction back).
    member_write = await session.begin_nested()
    async with as_user(session, s.user_id, s.company_id):
      await insert_order(session, s.company_id, s.user_id, customer, quote)
    await member_write.rollback()

    # Live invoice: the refusal is the registry code, not a permission error from the FOR UPDATE lock on the quote row.
    await insert_converted(session, s.company_id, s.user_id, customer, quote)
    async with as_user(session, s.user_id, s.company_id), refused(session, "INVOICE_QUOTE_ALREADY_INVOICED"):
      await insert_order(session, s.company_id, s.user_id, customer, quote)

  async def test_locks_the_quote_decision_in_accepted_while_a_live_kundorder_exists(self, session: AsyncSession) -> None:
    s = await seed_company(session)
    customer = await insert_customer(session, s.company_id, s.user_id)
    quote = await insert_source(session, s.company_id, s.user_id, customer, "quote")
    order = await insert_order(session, s.company_id, s.user_id, customer, quote)

    for decision in ("declined", "open"):
      async with refused(session, "INVOICE_QUOTE_ALREADY_ORDERED"):
        await set_quote_status(session, quote, decision)
    # Re-affirming accepted (what the conversions write) is not a decision change.
    await set_quote_status(session, quote, "accepted")

    await set_order_status(session, order, "cancelled")
    await set_quote_status(session, quote, "declined")
    assert await scalar(session, "SELECT quote_status FROM invoices WHERE id = :id", id=quote) == "declined"

  async def test_still_guards_a_non_active_company(self, session: AsyncSession) -> None:
    # One user, two companies, active company = A: the guard on B's quote holds for a write in B.
    s = await seed_company(session)
    company_b = await insert_company(session, s.user_id, name="Other AB")
    await insert_company_member(session, company_b, s.user_id, "owner")
    await set_active_company(session, s.user_id, s.company_id)
    customer_b = await insert_customer(session, company_b, s.user_id)
    quote_b = await insert_source(session, company_b, s.user_id, customer_b, "quote")
    await insert_converted(session, company_b, s.user_id, customer_b, quote_b)

    async with as_user(session, s.user_id):
      assert await get_active_company_id(session, s.user_id) == s.company_id
      async with refused(session, "INVOICE_QUOTE_ALREADY_INVOICED"):
        await insert_order(session, company_b, s.user_id, customer_b, quote_b)

  async def test_refuses_a_source_document_from_another_company_instead_of_inspecting_it(self, session: AsyncSession) -> None:
    a = await seed_company(session)
    b = await seed_company(session)
    customer_a = await insert_customer(session, a.company_id, a.user_id)
    customer_b = await insert_customer(session, b.company_id, b.user_id)
    quote_b = await insert_source(session, b.company_id, b.user_id, customer_b, "quote")

    async with refused(session, "SALES_ORDER_SOURCE_COMPANY_MISMATCH"):
      await insert_order(session, a.company_id, a.user_id, customer_a, quote_b)
    async with refused(session, "INVOICE_CONVERT_SOURCE_COMPANY_MISMATCH"):
      await insert_converted(session, a.company_id, a.user_id, customer_a, quote_b)
    # A cancelled row points nowhere live and is not inspected either way.
    assert await insert_order(session, a.company_id, a.user_id, customer_a, quote_b, "cancelled")


@pytest.fixture(scope="module")
def scratch_url(worker_id: str) -> Iterator[str]:
  with scratch_database(worker_id, "quote_source_conversion") as url:
    yield url


@pytest_asyncio.fixture
async def scratch_engine(scratch_url: str) -> AsyncIterator[AsyncEngine]:
  engine = create_async_engine(scratch_url, pool_size=3)
  try:
    yield engine
  finally:
    await engine.dispose()


async def test_serializes_a_concurrent_order_and_invoice_conversion_on_the_quote_row(scratch_engine: AsyncEngine) -> None:
  async with AsyncSession(scratch_engine, expire_on_commit=False) as seed:
    s = await seed_company(seed)
    customer = await insert_customer(seed, s.company_id, s.user_id)
    quote = await insert_source(seed, s.company_id, s.user_id, customer, "quote")
    await seed.commit()

  async with AsyncSession(scratch_engine, expire_on_commit=False) as a, AsyncSession(scratch_engine, expire_on_commit=False) as b:
    # A: the order insert takes the quote row lock and sees no invoice.
    await a.execute(text(_ORDER_INSERT), {"id": uuid4(), "c": s.company_id, "u": s.user_id, "cu": customer, "s": "draft", "src": quote})
    # B: the invoice insert queues behind A's lock instead of passing its own (stale) check.
    params: dict[str, Any] = {"id": uuid4(), "u": s.user_id, "c": s.company_id, "cu": customer, "s": "draft", "src": quote}
    pending = asyncio.create_task(b.execute(text(_CONVERTED_INSERT), params))
    await asyncio.sleep(0.3)
    assert not pending.done()

    await a.commit()
    with pytest.raises(DBAPIError, match="INVOICE_QUOTE_ALREADY_ORDERED"):
      await pending
    await b.rollback()

  async with AsyncSession(scratch_engine) as check:
    live = await scalar(check, "SELECT count(*) FROM sales_orders WHERE source_invoice_id = :q AND status <> 'cancelled'", q=quote)
    assert live == 1
