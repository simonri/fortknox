"""Port of tests/pg/invoice-payment-row-invariant.pg.test.ts: a paid customer invoice whose posted payment voucher has no
invoice_payments row is counted, a row clears it, and sandbox companies are left out. The TS's third case read the SQL
function's grants; the check is Python here, so there is nothing to grant."""

from datetime import date
from decimal import Decimal
from uuid import UUID

import pytest
from api.invoices.payment_row_invariant import check_invoice_payment_row_invariant
from api.tests.fixtures.pg import Line, Seeded, insert_posted_journal_entry, scalar, seed_company
from api.tests.invoicing.conftest import insert_invoice, upsert_settings
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio


async def paid_invoice_with_voucher(session: AsyncSession) -> tuple[Seeded, UUID, UUID]:
  seeded = await seed_company(session)
  invoice = await insert_invoice(
    session,
    seeded.company_id,
    seeded.user_id,
    status="paid",
    invoice_number="F-1",
    invoice_date=date(2026, 8, 1),
    due_date=date(2026, 8, 31),
    document_type="invoice",
    paid_amount=Decimal(12500),
    remaining_amount=Decimal(0),
  )
  voucher = await insert_posted_journal_entry(
    session,
    seeded,
    entry_date=date(2026, 8, 28),
    description="Betalning kundfaktura",
    source_type="invoice_paid",
    source_id=invoice,
    voucher_number=1,
    lines=[Line("1930", debit_amount=12500), Line("1510", credit_amount=12500)],
  )
  return seeded, invoice, voucher


class TestCheckInvoicePaymentRowInvariant:
  async def test_counts_a_paid_invoice_whose_payment_voucher_has_no_payment_row_and_a_row_clears_it(self, session: AsyncSession) -> None:
    timeout = await scalar(session, "SELECT current_setting('statement_timeout')")
    nothing = {"missing_payment_rows": 0, "companies": 0, "sample_invoice_ids": []}
    assert await check_invoice_payment_row_invariant(session) == nothing
    seeded, invoice, voucher = await paid_invoice_with_voucher(session)
    _, other, _ = await paid_invoice_with_voucher(session)

    assert await check_invoice_payment_row_invariant(session) == {
      "missing_payment_rows": 2,
      "companies": 2,
      "sample_invoice_ids": sorted([str(invoice), str(other)]),
    }
    assert await scalar(session, "SELECT current_setting('statement_timeout')") == timeout

    await session.execute(
      text("""
        INSERT INTO invoice_payments (user_id, company_id, invoice_id, payment_date, amount, currency, journal_entry_id)
        VALUES (:u, :c, :i, '2026-08-28', 12500, 'SEK', :j)
      """),
      {"u": seeded.user_id, "c": seeded.company_id, "i": invoice, "j": voucher},
    )
    assert await check_invoice_payment_row_invariant(session) == {"missing_payment_rows": 1, "companies": 1, "sample_invoice_ids": [str(other)]}

  async def test_leaves_sandbox_companies_out_their_books_are_demo_data(self, session: AsyncSession) -> None:
    seeded, _, _ = await paid_invoice_with_voucher(session)
    await upsert_settings(session, seeded.company_id, seeded.user_id, is_sandbox=True)
    assert (await check_invoice_payment_row_invariant(session))["missing_payment_rows"] == 0
