"""Port of tests/pg/transaction_voucher_links.pg.test.ts (7): the kept SQL trigger block_contradictory_invoice_denorm
refuses a transactions.invoice_id / supplier_invoice_id that contradicts a payment row, and the kept SQL
is_transaction_booked(uuid) is true when the row carries journal_entry_id, an invoice_payments row or a
transaction_voucher_links row, false otherwise.

The TS wrote through the superuser pool to exercise the trigger and the helper's SQL; here the rows go through the
test's session on the trusted path (no user in the session context), with every accounting guard on.
"""

from datetime import date
from uuid import UUID, uuid4

import pytest
from api.tests.banking.pg_world import scalar
from api.tests.fixtures.pg import Line, Seeded, insert_posted_journal_entry, refused, seed_company
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio


async def insert_customer(session: AsyncSession, s: Seeded) -> UUID:
  customer_id = uuid4()
  await session.execute(
    text("""INSERT INTO customers (id, user_id, company_id, name, customer_type, country)
            VALUES (:id, :u, :c, 'Kund AB', 'swedish_business', 'SE')"""),
    {"id": customer_id, "u": s.user_id, "c": s.company_id},
  )
  return customer_id


async def insert_invoice(session: AsyncSession, s: Seeded, customer_id: UUID, total: int = 1000) -> UUID:
  invoice_id = uuid4()
  await session.execute(
    text("""INSERT INTO invoices
              (id, user_id, company_id, customer_id, invoice_number, invoice_date, due_date, status,
               currency, subtotal, vat_amount, total, paid_amount, remaining_amount, vat_treatment)
            VALUES (:id, :u, :c, :cust, :number, '2026-06-01', '2026-07-01', 'sent', 'SEK',
                    :total, 0, :total, 0, :total, 'standard_25')"""),
    {"id": invoice_id, "u": s.user_id, "c": s.company_id, "cust": customer_id, "number": f"F-{invoice_id.hex[:10]}", "total": total},
  )
  return invoice_id


async def insert_supplier(session: AsyncSession, s: Seeded) -> UUID:
  supplier_id = uuid4()
  await session.execute(
    text("""INSERT INTO suppliers (id, user_id, company_id, name, supplier_type, country, default_payment_terms, default_currency)
            VALUES (:id, :u, :c, 'Leverantör AB', 'swedish_business', 'SE', 30, 'SEK')"""),
    {"id": supplier_id, "u": s.user_id, "c": s.company_id},
  )
  return supplier_id


_arrival = iter(range(1, 1_000_000))


async def insert_supplier_invoice(session: AsyncSession, s: Seeded, supplier_id: UUID, total: int = 1000) -> UUID:
  supplier_invoice_id = uuid4()
  arrival_number = next(_arrival)
  await session.execute(
    text("""INSERT INTO supplier_invoices
              (id, user_id, company_id, supplier_id, arrival_number, supplier_invoice_number,
               invoice_date, due_date, received_date, status, currency,
               subtotal, vat_amount, total, paid_amount, remaining_amount,
               vat_treatment, reverse_charge, is_credit_note)
            VALUES (:id, :u, :c, :sup, :arrival, :number, '2026-06-01', '2026-07-01', '2026-06-02',
                    'approved', 'SEK', :total, 0, :total, 0, :total, 'standard_25', false, false)"""),
    {
      "id": supplier_invoice_id,
      "u": s.user_id,
      "c": s.company_id,
      "sup": supplier_id,
      "arrival": arrival_number,
      "number": f"LF-{arrival_number}",
      "total": total,
    },
  )
  return supplier_invoice_id


async def insert_transaction(session: AsyncSession, s: Seeded, amount: int = 1000) -> UUID:
  transaction_id = uuid4()
  await session.execute(
    text("""INSERT INTO transactions (id, user_id, company_id, date, description, amount, currency, category)
            VALUES (:id, :u, :c, '2026-06-05', 'Bank transfer', :amount, 'SEK', 'uncategorized')"""),
    {"id": transaction_id, "u": s.user_id, "c": s.company_id, "amount": amount},
  )
  return transaction_id


async def posted_entry(session: AsyncSession, s: Seeded, debit: str, credit: str) -> UUID:
  """The TS's draft voucher 1 in series A on 2026-06-05, its two lines, then draft -> posted."""
  return await insert_posted_journal_entry(
    session,
    s,
    voucher_number=1,
    entry_date=date(2026, 6, 5),
    description="Test",
    lines=(Line(debit, debit_amount=1000), Line(credit, credit_amount=1000)),
  )


async def insert_invoice_payment(session: AsyncSession, s: Seeded, invoice_id: UUID, entry_id: UUID, transaction_id: UUID) -> None:
  await session.execute(
    text("""INSERT INTO invoice_payments (user_id, company_id, invoice_id, payment_date, amount, currency, journal_entry_id, transaction_id)
            VALUES (:u, :c, :inv, '2026-06-05', 1000, 'SEK', :je, :tx)"""),
    {"u": s.user_id, "c": s.company_id, "inv": invoice_id, "je": entry_id, "tx": transaction_id},
  )


async def booked(session: AsyncSession, transaction_id: UUID) -> bool:
  return await scalar(session, "SELECT is_transaction_booked(:id)", id=transaction_id)


class TestBlockContradictoryInvoiceDenormTrigger:
  async def test_blocks_an_update_that_sets_invoice_id_to_a_value_contradicting_an_invoice_payments_row(self, session: AsyncSession) -> None:
    s = await seed_company(session)
    customer_id = await insert_customer(session, s)
    invoice_a = await insert_invoice(session, s, customer_id, 1000)
    invoice_b = await insert_invoice(session, s, customer_id, 2000)
    tx_id = await insert_transaction(session, s, 1000)
    je_id = await posted_entry(session, s, "1930", "1510")
    await insert_invoice_payment(session, s, invoice_a, je_id, tx_id)

    async with refused(session, "contradicts invoice_payments"):
      await session.execute(text("UPDATE transactions SET invoice_id = :inv WHERE id = :id"), {"inv": invoice_b, "id": tx_id})

  async def test_permits_an_update_that_sets_invoice_id_to_the_same_value_as_the_existing_payment_row(self, session: AsyncSession) -> None:
    s = await seed_company(session)
    customer_id = await insert_customer(session, s)
    invoice_a = await insert_invoice(session, s, customer_id, 1000)
    tx_id = await insert_transaction(session, s, 1000)
    je_id = await posted_entry(session, s, "1930", "1510")
    await insert_invoice_payment(session, s, invoice_a, je_id, tx_id)

    result = await session.execute(text("UPDATE transactions SET invoice_id = :inv WHERE id = :id"), {"inv": invoice_a, "id": tx_id})
    assert result.rowcount == 1  # type: ignore[attr-defined]

  async def test_blocks_an_update_that_sets_supplier_invoice_id_to_a_value_contradicting_a_supplier_invoice_payments_row(self, session: AsyncSession) -> None:
    s = await seed_company(session)
    supplier_id = await insert_supplier(session, s)
    si_a = await insert_supplier_invoice(session, s, supplier_id, 1000)
    si_b = await insert_supplier_invoice(session, s, supplier_id, 2000)
    tx_id = await insert_transaction(session, s, -1000)
    je_id = await posted_entry(session, s, "2440", "1930")
    await session.execute(
      text("""INSERT INTO supplier_invoice_payments
                (user_id, company_id, supplier_invoice_id, payment_date, amount, currency, journal_entry_id, transaction_id)
              VALUES (:u, :c, :si, '2026-06-05', 1000, 'SEK', :je, :tx)"""),
      {"u": s.user_id, "c": s.company_id, "si": si_a, "je": je_id, "tx": tx_id},
    )

    async with refused(session, "contradicts supplier_invoice_payments"):
      await session.execute(text("UPDATE transactions SET supplier_invoice_id = :si WHERE id = :id"), {"si": si_b, "id": tx_id})


class TestIsTransactionBooked:
  async def test_returns_false_for_a_fresh_unbooked_transaction(self, session: AsyncSession) -> None:
    s = await seed_company(session)
    tx_id = await insert_transaction(session, s)
    assert await booked(session, tx_id) is False

  async def test_returns_true_when_journal_entry_id_is_set(self, session: AsyncSession) -> None:
    s = await seed_company(session)
    tx_id = await insert_transaction(session, s)
    je_id = await posted_entry(session, s, "1930", "3001")
    await session.execute(text("UPDATE transactions SET journal_entry_id = :je WHERE id = :id"), {"je": je_id, "id": tx_id})
    assert await booked(session, tx_id) is True

  async def test_returns_true_when_only_an_invoice_payments_row_references_the_tx(self, session: AsyncSession) -> None:
    s = await seed_company(session)
    customer_id = await insert_customer(session, s)
    invoice_id = await insert_invoice(session, s, customer_id)
    tx_id = await insert_transaction(session, s)
    je_id = await posted_entry(session, s, "1930", "1510")
    # No journal_entry_id on the row, but a payment row references it (the multi-allocation case).
    await insert_invoice_payment(session, s, invoice_id, je_id, tx_id)
    assert await booked(session, tx_id) is True

  async def test_returns_true_when_only_a_transaction_voucher_links_row_references_the_tx(self, session: AsyncSession) -> None:
    s = await seed_company(session)
    tx_id = await insert_transaction(session, s)
    je_id = await posted_entry(session, s, "1930", "3001")
    await session.execute(
      text("""INSERT INTO transaction_voucher_links (user_id, company_id, transaction_id, journal_entry_id, allocated_amount)
              VALUES (:u, :c, :tx, :je, 1000)"""),
      {"u": s.user_id, "c": s.company_id, "tx": tx_id, "je": je_id},
    )
    assert await booked(session, tx_id) is True
