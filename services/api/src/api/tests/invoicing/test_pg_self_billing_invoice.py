"""Port of tests/pg/self-billing-invoice.pg.test.ts: the constraints of 20260613100000_self_billing_received_invoices.

- invoices_self_billed_numbering: a self-billed row carries the counterparty's number in external_invoice_number and never
  an own one.
- invoices_sent_requires_number: loosened so a self-billed row may be 'sent' with a NULL own invoice_number (its löpnummer
  is the external number)."""

from datetime import date
from decimal import Decimal
from uuid import UUID, uuid4

import pytest
from api.tests.fixtures.pg import Seeded, refused, seed_company
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio


async def insert_customer(session: AsyncSession, seeded: Seeded) -> UUID:
  customer_id = uuid4()
  await session.execute(
    text("INSERT INTO customers (id, user_id, company_id, name) VALUES (:id, :u, :c, 'Stora Bolaget AB')"),
    {"id": customer_id, "u": seeded.user_id, "c": seeded.company_id},
  )
  return customer_id


async def insert_self_billed(
  session: AsyncSession,
  seeded: Seeded,
  customer_id: UUID,
  *,
  invoice_number: str | None,
  external_number: str | None,
  is_self_billed: bool = True,
) -> UUID:
  invoice_id = uuid4()
  await session.execute(
    text("""
      INSERT INTO invoices
        (id, user_id, company_id, customer_id, invoice_number,
         is_self_billed, external_invoice_number, received_date,
         invoice_date, due_date, currency, subtotal, vat_amount, total,
         vat_treatment, vat_rate, moms_ruta, status)
      VALUES (:id, :u, :c, :customer, :number,
              :self_billed, :external, :received,
              :invoiced, :due, 'SEK', :subtotal, :vat, :total,
              'standard_25', 25, '05', 'sent')
    """),
    {
      "id": invoice_id,
      "u": seeded.user_id,
      "c": seeded.company_id,
      "customer": customer_id,
      "number": invoice_number,
      "self_billed": is_self_billed,
      "external": external_number,
      "received": date(2026, 6, 2),
      "invoiced": date(2026, 6, 1),
      "due": date(2026, 6, 30),
      "subtotal": Decimal(10000),
      "vat": Decimal(2500),
      "total": Decimal(12500),
    },
  )
  return invoice_id


class TestSelfBillingInvoiceConstraints:
  async def test_accepts_a_self_billed_sale_external_number_set_own_number_null_status_sent(self, session: AsyncSession) -> None:
    seeded = await seed_company(session)
    customer_id = await insert_customer(session, seeded)
    invoice_id = await insert_self_billed(session, seeded, customer_id, invoice_number=None, external_number="KUND-55012")
    row = (await session.execute(text("SELECT is_self_billed, external_invoice_number FROM invoices WHERE id = :id"), {"id": invoice_id})).one()
    assert tuple(row) == (True, "KUND-55012")

  async def test_rejects_a_self_billed_row_that_also_carries_an_own_invoice_number(self, session: AsyncSession) -> None:
    seeded = await seed_company(session)
    customer_id = await insert_customer(session, seeded)
    async with refused(session, "invoices_self_billed_numbering"):
      await insert_self_billed(session, seeded, customer_id, invoice_number="F-2026001", external_number="KUND-55012")

  async def test_rejects_a_self_billed_row_with_no_external_invoice_number(self, session: AsyncSession) -> None:
    seeded = await seed_company(session)
    customer_id = await insert_customer(session, seeded)
    async with refused(session, "invoices_self_billed_numbering"):
      await insert_self_billed(session, seeded, customer_id, invoice_number=None, external_number=None)

  async def test_still_rejects_a_non_self_billed_sent_invoice_with_a_null_number(self, session: AsyncSession) -> None:
    seeded = await seed_company(session)
    customer_id = await insert_customer(session, seeded)
    async with refused(session, "invoices_sent_requires_number"):
      await insert_self_billed(session, seeded, customer_id, invoice_number=None, external_number=None, is_self_billed=False)
