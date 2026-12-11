"""Port of tests/pg/event-log-first-use-invoice-sent.pg.test.ts: invoice.sent reaches event_log on the first event.

Accounted wired lib/init lazily on the first emit and counted its loads; Fortknox wires the event handlers at import
time (api.events.registry, imported by the app and the worker; DECISIONS 2026-12-02, events.delta.01), so the 'loads
lib/init only on the event' half has no counterpart: what carries over is that issuing through
api.invoices.issue_and_book.issue_and_book_invoice, the issue core mark-sent and bulk Bokför share, writes the
event_log row before the call returns. sql-supabase-client.ts's role hop is the test's AsyncSession (it is replaced,
PLAN 4.1 step 4).
"""

from datetime import date
from typing import Any
from uuid import uuid4

import pytest
from api.events import registry
from api.invoices.issue_and_book import issue_and_book_invoice
from api.tests.fixtures.pg import seed_company
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio


class TestInvoiceSentOnFirstUse:
  async def test_issuing_writes_the_event_log_row_before_the_call_returns(self, session: AsyncSession) -> None:
    registry.register_all()
    seeded = await seed_company(session)
    user_id, company_id = seeded.user_id, seeded.company_id
    customer_id = uuid4()
    invoice_id = uuid4()
    await session.execute(text("INSERT INTO company_settings (user_id, company_id) VALUES (:u, :c)"), {"u": user_id, "c": company_id})
    await session.execute(
      text("""
        INSERT INTO customers (id, company_id, user_id, name, customer_type)
        VALUES (:id, :c, :u, 'PG first-use customer', 'swedish_business')
      """),
      {"id": customer_id, "c": company_id, "u": user_id},
    )
    # A proforma: the same issue and invoice.sent path as an invoice, without the verifikat and the PDF archive a real
    # invoice adds on the way.
    await session.execute(
      text("""
        INSERT INTO invoices (id, company_id, user_id, customer_id, document_type, invoice_date, due_date,
          status, currency, subtotal, vat_amount, total, paid_amount, remaining_amount, vat_treatment, vat_rate)
        VALUES (:id, :c, :u, :cust, 'proforma', :invoice_date, :due_date,
          'draft', 'SEK', 100, 25, 125, 0, 125, 'standard_25', 25)
      """),
      {"id": invoice_id, "c": company_id, "u": user_id, "cust": customer_id, "invoice_date": date(2026, 1, 2), "due_date": date(2026, 2, 1)},
    )
    row = (await session.execute(text("SELECT * FROM invoices WHERE id = :id"), {"id": invoice_id})).mappings().one()
    invoice: dict[str, Any] = {**row, "customer": {"id": str(customer_id), "name": "PG first-use customer"}, "items": []}

    result = await issue_and_book_invoice(
      session,
      company_id=company_id,
      user_id=user_id,
      invoice=invoice,
      settings={"entity_type": "aktiebolag", "vat_registered": False},
    )

    assert result.ok is True
    assert result.journal_entry_id is None
    rows = await session.execute(
      text("SELECT event_type, entity_id, user_id FROM event_log WHERE company_id = :c ORDER BY sequence"),
      {"c": company_id},
    )
    assert [tuple(r) for r in rows] == [("invoice.sent", invoice_id, user_id)]
    status = await session.scalar(text("SELECT status FROM invoices WHERE id = :id"), {"id": invoice_id})
    assert status == "sent"
