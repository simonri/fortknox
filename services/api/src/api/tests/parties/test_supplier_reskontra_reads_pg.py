"""get_supplier_ledger_invoices beyond the population case of tests/integrity/test_pg_reskontra_population_rpc.py: the
facts of a row, live, as of a date and for one supplier, as src/lib/reports/supplier-ledger-invoices.ts types them."""

from datetime import date
from decimal import Decimal
from typing import Any
from uuid import UUID, uuid4

import pytest
from api.parties.reskontra_reads import get_supplier_ledger_invoices
from api.tests.fixtures.pg import Line, Seeded, as_user, insert_posted_journal_entry, insert_user, seed_company
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio


async def insert_supplier(session: AsyncSession, s: Seeded, name: str = "Leverantör AB") -> UUID:
  supplier_id = uuid4()
  await session.execute(
    text("INSERT INTO suppliers (id, user_id, company_id, name) VALUES (:id, :u, :c, :n)"),
    {"id": supplier_id, "u": s.user_id, "c": s.company_id, "n": name},
  )
  return supplier_id


async def insert_supplier_invoice(session: AsyncSession, s: Seeded, supplier_id: UUID, n: int, **values: Any) -> str:
  row = {"status": "approved", "total": 1000, "paid": 0, "remaining": 1000, "paid_at": None, "entry": None, **values}
  invoice_id = UUID(int=n)
  await session.execute(
    text("""
      INSERT INTO supplier_invoices
        (id, user_id, company_id, supplier_id, arrival_number, supplier_invoice_number, invoice_date, due_date, status,
         currency, subtotal, vat_amount, total, paid_amount, remaining_amount, paid_at, registration_journal_entry_id)
      VALUES (:id, :u, :c, :supplier, :n, :number, '2026-02-01', '2026-03-01', :status, 'SEK', :total, 0, :total, :paid,
              :remaining, CAST(CAST(:paid_at AS text) AS timestamptz), :entry)
    """),
    {"id": invoice_id, "u": s.user_id, "c": s.company_id, "supplier": supplier_id, "n": n, "number": f"L-{n}", **row},
  )
  return str(invoice_id)


async def pay(session: AsyncSession, s: Seeded, invoice_id: str, amount: int, on: date) -> None:
  await session.execute(
    text("INSERT INTO supplier_invoice_payments (user_id, company_id, supplier_invoice_id, payment_date, amount) VALUES (:u, :c, :si, :d, :a)"),
    {"u": s.user_id, "c": s.company_id, "si": UUID(invoice_id), "d": on, "a": amount},
  )


class TestSupplierLedgerInvoiceFacts:
  async def test_live_reads_the_open_invoices_with_their_supplier_and_no_payment_facts(self, session: AsyncSession) -> None:
    s = await seed_company(session)
    supplier = await insert_supplier(session, s)
    part_paid = await insert_supplier_invoice(session, s, supplier, 1, status="partially_paid", paid=400, remaining=600)
    await pay(session, s, part_paid, 400, date(2026, 3, 1))
    await insert_supplier_invoice(session, s, supplier, 2, status="paid", paid=1000, remaining=0, paid_at="2026-03-01T10:00:00Z")
    await insert_supplier_invoice(session, s, supplier, 3, status="credited")
    async with as_user(session, s.user_id, s.company_id):
      rows = await get_supplier_ledger_invoices(session, s.company_id)
    assert rows == [
      {
        "id": part_paid,
        "supplier_id": str(supplier),
        "supplier_name": "Leverantör AB",
        "supplier_invoice_number": "L-1",
        "arrival_number": 1,
        "invoice_date": "2026-02-01",
        "due_date": "2026-03-01",
        "status": "partially_paid",
        "total": Decimal(1000),
        "paid_amount": Decimal(400),
        "remaining_amount": Decimal(600),
        "currency": "SEK",
        "exchange_rate": None,
        "paid_at": None,
        "registration_journal_entry_id": None,
        "has_payment_rows": False,
        "payment_amounts": None,
        "registration_entry": None,
      }
    ]

  async def test_as_of_a_date_lists_the_payments_made_by_it_and_knows_of_later_ones(self, session: AsyncSession) -> None:
    s = await seed_company(session)
    supplier = await insert_supplier(session, s)
    invoice = await insert_supplier_invoice(session, s, supplier, 1, status="paid", paid=1000, remaining=0, paid_at="2026-04-15T10:00:00Z")
    await pay(session, s, invoice, 400, date(2026, 3, 31))
    await pay(session, s, invoice, 600, date(2026, 4, 15))

    async def facts(as_of: str) -> list[tuple[bool, list[Decimal] | None]]:
      rows = await get_supplier_ledger_invoices(session, s.company_id, as_of)
      return [(row["has_payment_rows"], row["payment_amounts"]) for row in rows]

    assert await facts("2026-01-31") == []
    assert await facts("2026-03-30") == [(True, [])]
    assert await facts("2026-03-31") == [(True, [Decimal(400)])]
    # Settled in full by the date: the ledger walk would drop it.
    assert await facts("2026-04-15") == []

  async def test_one_supplier_comes_with_the_posted_registration_verifikat(self, session: AsyncSession) -> None:
    s = await seed_company(session)
    supplier, other = await insert_supplier(session, s), await insert_supplier(session, s, "Annan AB")
    entry = await insert_posted_journal_entry(
      session,
      s,
      voucher_number=7,
      entry_date=date(2026, 2, 1),
      description="Leverantörsfaktura L-1",
      source_type="supplier_invoice_registered",
      lines=(Line("6540", debit_amount=1000), Line("2440", credit_amount=1000)),
    )
    booked = await insert_supplier_invoice(session, s, supplier, 1, entry=entry)
    unbooked = await insert_supplier_invoice(session, s, supplier, 2)
    await insert_supplier_invoice(session, s, other, 3)
    rows = await get_supplier_ledger_invoices(session, s.company_id, supplier_id=supplier)
    assert [(row["id"], row["registration_entry"]) for row in rows] == [
      (booked, {"voucher_number": 7, "voucher_series": "A", "description": "Leverantörsfaktura L-1", "entry_date": "2026-02-01"}),
      (unbooked, None),
    ]
    everyone = await get_supplier_ledger_invoices(session, s.company_id)
    assert (len(everyone), {str(row["registration_entry"]) for row in everyone}) == (3, {"None"})

  async def test_answers_nothing_to_a_signed_in_user_outside_the_company(self, session: AsyncSession) -> None:
    s = await seed_company(session)
    await insert_supplier_invoice(session, s, await insert_supplier(session, s), 1)
    stranger = await insert_user(session)
    async with as_user(session, stranger):
      assert await get_supplier_ledger_invoices(session, s.company_id) == []
