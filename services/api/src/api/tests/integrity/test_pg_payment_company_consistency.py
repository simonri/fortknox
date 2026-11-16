"""Port of tests/pg/payment-company-consistency.pg.test.ts (20260619130000_payment_company_consistency.sql).

invoice_payments and supplier_invoice_payments are the only two child tables carrying BOTH a parent FK and their own
company_id. A row whose company_id disagrees with its parent's is a tenant-isolation defect. The BEFORE INSERT/UPDATE
triggers (enforce_payment_company_consistency, kept SQL) make a mismatched pair impossible to persist however it is
written, so these probes run with no user context, as Accounted's went through the superuser pool.
"""

import itertools
import time
from uuid import UUID, uuid4

import pytest
from api.tests.fixtures.pg import refused, seed_company
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio

_arrival_seq = itertools.count()


async def _seed_customer_invoice(session: AsyncSession, user_id: UUID, company_id: UUID, total: int = 1000) -> UUID:
  customer_id = uuid4()
  await session.execute(
    text("INSERT INTO customers (id, user_id, company_id, name, customer_type) VALUES (:id, :u, :c, 'Test Kund AB', 'swedish_business')"),
    {"id": customer_id, "u": user_id, "c": company_id},
  )
  invoice_id = uuid4()
  await session.execute(
    text("""
      INSERT INTO invoices
        (id, user_id, company_id, customer_id, invoice_number, invoice_date, due_date,
         currency, subtotal, vat_amount, total, vat_treatment, vat_rate, status,
         paid_amount, remaining_amount)
      VALUES (:id, :u, :c, :customer, :number, '2026-04-01', '2026-05-01', 'SEK',
              :total, 0, :total, 'standard_25', 25, 'sent', 0, :total)
    """),
    {"id": invoice_id, "u": user_id, "c": company_id, "customer": customer_id, "number": f"F-{str(invoice_id)[:8]}", "total": total},
  )
  return invoice_id


async def _seed_supplier_invoice(session: AsyncSession, user_id: UUID, company_id: UUID, total: int = 1000) -> UUID:
  supplier_id = uuid4()
  await session.execute(
    text("""
      INSERT INTO suppliers (id, user_id, company_id, name, supplier_type, country, default_payment_terms, default_currency)
      VALUES (:id, :u, :c, 'Leverantör AB', 'swedish_business', 'SE', 30, 'SEK')
    """),
    {"id": supplier_id, "u": user_id, "c": company_id},
  )
  supplier_invoice_id = uuid4()
  arrival_number = (int(time.time() * 1000) % 1_000_000) * 1000 + next(_arrival_seq)
  await session.execute(
    text("""
      INSERT INTO supplier_invoices
        (id, user_id, company_id, supplier_id, arrival_number, supplier_invoice_number,
         invoice_date, due_date, received_date, status, currency,
         subtotal, vat_amount, total, paid_amount, remaining_amount,
         vat_treatment, reverse_charge, is_credit_note)
      VALUES (:id, :u, :c, :supplier, :arrival, :number, '2026-04-01', '2026-05-01', '2026-04-01', 'approved', 'SEK',
              :total, 0, :total, 0, :total, 'standard_25', false, false)
    """),
    {
      "id": supplier_invoice_id,
      "u": user_id,
      "c": company_id,
      "supplier": supplier_id,
      "arrival": arrival_number,
      "number": f"LF-{arrival_number}",
      "total": total,
    },
  )
  return supplier_invoice_id


INSERT_INVOICE_PAYMENT = text("""
  INSERT INTO invoice_payments (user_id, company_id, invoice_id, payment_date, amount, currency)
  VALUES (:u, :c, :parent, '2026-05-05', 100, 'SEK')
  RETURNING id
""")

INSERT_SUPPLIER_PAYMENT = text("""
  INSERT INTO supplier_invoice_payments (user_id, company_id, supplier_invoice_id, payment_date, amount, currency)
  VALUES (:u, :c, :parent, '2026-05-05', 100, 'SEK')
  RETURNING id
""")

INVOICE_MISMATCH = r"(?i)does not match invoices\.company_id"
SUPPLIER_MISMATCH = r"(?i)does not match supplier_invoices\.company_id"


class TestInvoicePaymentsCompanyConsistency:
  async def test_accepts_a_payment_whose_company_id_matches_its_invoice(self, session: AsyncSession) -> None:
    a = await seed_company(session)
    invoice_id = await _seed_customer_invoice(session, a.user_id, a.company_id)

    rows = (await session.execute(INSERT_INVOICE_PAYMENT, {"u": a.user_id, "c": a.company_id, "parent": invoice_id})).all()
    assert len(rows) == 1
    assert rows[0].id

  async def test_rejects_a_payment_whose_company_id_is_a_different_tenant_than_its_invoice(self, session: AsyncSession) -> None:
    a = await seed_company(session)
    b = await seed_company(session)
    invoice_id = await _seed_customer_invoice(session, a.user_id, a.company_id)

    # company_id = B but the invoice belongs to A: the trigger must raise.
    async with refused(session, INVOICE_MISMATCH):
      await session.execute(INSERT_INVOICE_PAYMENT, {"u": b.user_id, "c": b.company_id, "parent": invoice_id})

    # Nothing persisted.
    rows = (await session.execute(text("SELECT id FROM invoice_payments WHERE invoice_id = :i"), {"i": invoice_id})).all()
    assert rows == []

  async def test_rejects_an_update_that_points_company_id_at_a_foreign_tenant(self, session: AsyncSession) -> None:
    a = await seed_company(session)
    b = await seed_company(session)
    invoice_id = await _seed_customer_invoice(session, a.user_id, a.company_id)
    payment_id = (await session.execute(INSERT_INVOICE_PAYMENT, {"u": a.user_id, "c": a.company_id, "parent": invoice_id})).scalar_one()

    async with refused(session, INVOICE_MISMATCH):
      await session.execute(text("UPDATE invoice_payments SET company_id = :c WHERE id = :id"), {"c": b.company_id, "id": payment_id})

  async def test_rejects_rerouting_invoice_id_to_a_foreign_tenant_invoice(self, session: AsyncSession) -> None:
    a = await seed_company(session)
    b = await seed_company(session)
    invoice_a = await _seed_customer_invoice(session, a.user_id, a.company_id)
    invoice_b = await _seed_customer_invoice(session, b.user_id, b.company_id)
    payment_id = (await session.execute(INSERT_INVOICE_PAYMENT, {"u": a.user_id, "c": a.company_id, "parent": invoice_a})).scalar_one()

    # company_id stays A; only the parent FK is rerouted to B's invoice: the UPDATE OF invoice_id leg of the trigger.
    async with refused(session, INVOICE_MISMATCH):
      await session.execute(text("UPDATE invoice_payments SET invoice_id = :i WHERE id = :id"), {"i": invoice_b, "id": payment_id})


class TestSupplierInvoicePaymentsCompanyConsistency:
  async def test_accepts_a_payment_whose_company_id_matches_its_supplier_invoice(self, session: AsyncSession) -> None:
    a = await seed_company(session)
    supplier_invoice_id = await _seed_supplier_invoice(session, a.user_id, a.company_id)

    rows = (await session.execute(INSERT_SUPPLIER_PAYMENT, {"u": a.user_id, "c": a.company_id, "parent": supplier_invoice_id})).all()
    assert len(rows) == 1
    assert rows[0].id

  async def test_rejects_a_payment_whose_company_id_is_a_different_tenant_than_its_supplier_invoice(self, session: AsyncSession) -> None:
    a = await seed_company(session)
    b = await seed_company(session)
    supplier_invoice_id = await _seed_supplier_invoice(session, a.user_id, a.company_id)

    async with refused(session, SUPPLIER_MISMATCH):
      await session.execute(INSERT_SUPPLIER_PAYMENT, {"u": b.user_id, "c": b.company_id, "parent": supplier_invoice_id})

    rows = (await session.execute(text("SELECT id FROM supplier_invoice_payments WHERE supplier_invoice_id = :i"), {"i": supplier_invoice_id})).all()
    assert rows == []

  async def test_rejects_an_update_that_points_company_id_at_a_foreign_tenant(self, session: AsyncSession) -> None:
    a = await seed_company(session)
    b = await seed_company(session)
    supplier_invoice_id = await _seed_supplier_invoice(session, a.user_id, a.company_id)
    payment_id = (await session.execute(INSERT_SUPPLIER_PAYMENT, {"u": a.user_id, "c": a.company_id, "parent": supplier_invoice_id})).scalar_one()

    async with refused(session, SUPPLIER_MISMATCH):
      await session.execute(text("UPDATE supplier_invoice_payments SET company_id = :c WHERE id = :id"), {"c": b.company_id, "id": payment_id})

  async def test_rejects_rerouting_supplier_invoice_id_to_a_foreign_tenant_invoice(self, session: AsyncSession) -> None:
    a = await seed_company(session)
    b = await seed_company(session)
    si_a = await _seed_supplier_invoice(session, a.user_id, a.company_id)
    si_b = await _seed_supplier_invoice(session, b.user_id, b.company_id)
    payment_id = (await session.execute(INSERT_SUPPLIER_PAYMENT, {"u": a.user_id, "c": a.company_id, "parent": si_a})).scalar_one()

    async with refused(session, SUPPLIER_MISMATCH):
      await session.execute(text("UPDATE supplier_invoice_payments SET supplier_invoice_id = :i WHERE id = :id"), {"i": si_b, "id": payment_id})
