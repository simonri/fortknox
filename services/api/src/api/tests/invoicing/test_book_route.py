"""Port of src/app/api/invoices/[id]/book/__tests__/route.test.ts (12): POST /invoices/{id}/book.

The TS mocked createInvoiceJournalEntry, the accrual schedules, the orphan cancel and linkToJournalEntry, and queued
the reads. Here the verifikat is the real one (api.bookkeeping through the engine), on a real fiscal period; the
generator is wrapped (`entries`) where a case asserts on its arguments, and the concurrent-claim case books the row
in between the generator and the claim, as the TS's empty CAS answer stood for.
"""

from datetime import UTC, date, datetime
from typing import Any
from uuid import UUID

import httpx
import pytest
from api.bookkeeping.delivered_invoice_document import DeliveredInvoiceDocument
from api.invoices import book_service
from api.models.user import User
from api.parties.rpc import RpcError
from api.tests.fixtures.pg import insert_fiscal_period
from api.tests.invoicing.conftest import insert_document, insert_invoice, upsert_settings
from api.tests.ledger.conftest import anonymous
from fastapi import FastAPI
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio

INVOICE_ID = UUID("41111111-1111-4111-8111-111111111111")
URL = f"/invoices/{INVOICE_ID}/book"


async def seed(session: AsyncSession, company: UUID, user: User, *, method: str = "accrual", period: bool = True, **invoice: Any) -> None:
  """makeUnbookedInvoice(): a sent invoice (10 000 + 2 500 moms) to 'Kunden AB' with one 25 % row, no verifikat."""
  await upsert_settings(session, company, user.id, accounting_method=method, entity_type="aktiebolag", defer_invoice_booking=True)
  if period:
    await insert_fiscal_period(session, user.id, company)
  customer = (
    await session.execute(text("INSERT INTO customers (user_id, company_id, name) VALUES (:u, :c, 'Kunden AB') RETURNING id"), {"u": user.id, "c": company})
  ).scalar_one()
  await insert_invoice(
    session,
    company,
    user.id,
    id=INVOICE_ID,
    customer_id=customer,
    **{"status": "sent", "invoice_number": "1001", "invoice_date": date(2026, 5, 1), **invoice},
  )
  await session.execute(
    text("""
      INSERT INTO invoice_items (invoice_id, sort_order, description, quantity, unit, unit_price, line_total, vat_rate, vat_amount)
      VALUES (:i, 0, 'Konsult', 1, 'st', 10000, 10000, 25, 2500)
    """),
    {"i": INVOICE_ID},
  )


async def journal_entry_id(session: AsyncSession) -> Any:
  return (await session.execute(text("SELECT journal_entry_id FROM invoices WHERE id = :i"), {"i": INVOICE_ID})).scalar_one()


async def test_returns_401_when_not_authenticated(app: FastAPI, company: UUID) -> None:
  assert (await anonymous(app, "POST", URL)).status_code == 401


async def test_returns_404_when_the_invoice_does_not_exist(client: httpx.AsyncClient, company: UUID) -> None:
  res = await client.post(URL)
  assert res.status_code == 404
  assert res.json()["error"]["code"] == "INVOICE_NOT_FOUND"


async def test_rejects_an_already_booked_invoice(client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User) -> None:
  await seed(session, company, user)
  from api.tests.invoicing.conftest import insert_draft_entry

  entry = await insert_draft_entry(session, company, user.id, source_id=INVOICE_ID)
  await session.execute(text("UPDATE invoices SET journal_entry_id = :j WHERE id = :i"), {"j": entry, "i": INVOICE_ID})
  res = await client.post(URL)
  assert res.status_code == 400
  assert res.json()["error"]["code"] == "INVOICE_BOOK_ALREADY_BOOKED"


async def test_rejects_credit_notes(client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User) -> None:
  original = await insert_invoice(session, company, user.id, status="credited", invoice_number="1000")
  await seed(session, company, user, credited_invoice_id=original)
  res = await client.post(URL)
  assert res.status_code == 400
  assert res.json()["error"]["code"] == "INVOICE_BOOK_NOT_BOOKABLE"


async def test_rejects_paid_invoices(client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User) -> None:
  await seed(session, company, user, status="paid", paid_amount=12500, remaining_amount=0, paid_at=datetime(2026, 5, 10, tzinfo=UTC))
  res = await client.post(URL)
  assert res.status_code == 400
  assert res.json()["error"]["code"] == "INVOICE_BOOK_INVALID_STATUS"


async def test_fails_closed_when_company_settings_cannot_be_read(client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User) -> None:
  await seed(session, company, user)
  await session.execute(text("DELETE FROM company_settings WHERE company_id = :c"), {"c": company})
  res = await client.post(URL)
  assert res.status_code == 500
  assert res.json()["error"]["code"] == "INVOICE_BOOK_FAILED"
  assert await journal_entry_id(session) is None


async def test_rejects_booking_under_the_cash_method(client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User) -> None:
  await seed(session, company, user, method="cash")
  res = await client.post(URL)
  assert res.status_code == 400
  assert res.json()["error"]["code"] == "INVOICE_BOOK_CASH_METHOD"
  assert (await session.execute(text("SELECT count(*) FROM journal_entries WHERE company_id = :c"), {"c": company})).scalar_one() == 0


async def test_refuses_a_locked_period_with_period_locked_before_generating_the_entry(
  client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User
) -> None:
  await seed(session, company, user)
  await session.execute(text("UPDATE fiscal_periods SET locked_at = '2026-02-01T00:00:00Z' WHERE company_id = :c"), {"c": company})
  res = await client.post(URL)
  body = res.json()
  assert res.status_code == 400
  assert body["error"]["code"] == "PERIOD_LOCKED"
  assert (await session.execute(text("SELECT count(*) FROM journal_entries WHERE company_id = :c"), {"c": company})).scalar_one() == 0


async def test_returns_400_when_no_fiscal_period_covers_the_invoice_date(client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User) -> None:
  await seed(session, company, user, period=False)
  res = await client.post(URL)
  assert res.status_code == 400
  assert res.json()["error"]["code"] == "INVOICE_BOOK_NO_FISCAL_PERIOD"


async def test_cancels_the_entry_and_returns_409_when_another_request_booked_first(
  client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, monkeypatch: pytest.MonkeyPatch
) -> None:
  await seed(session, company, user)
  from api.tests.invoicing.conftest import insert_draft_entry

  real = book_service.create_invoice_journal_entry
  cancels: list[tuple[Any, ...]] = []
  cancel = book_service.cancel_orphaned_payment_entry

  async def generate(*args: Any, **kwargs: Any) -> Any:
    entry = await real(*args, **kwargs)
    # Another request claims the invoice between this verifikat and the CAS link.
    other = await insert_draft_entry(session, company, user.id, source_id=INVOICE_ID)
    await session.execute(text("UPDATE invoices SET journal_entry_id = :j WHERE id = :i"), {"j": other, "i": INVOICE_ID})
    return entry

  async def record_cancel(*args: Any) -> None:
    cancels.append(args)
    await cancel(*args)

  monkeypatch.setattr(book_service, "create_invoice_journal_entry", generate)
  monkeypatch.setattr(book_service, "cancel_orphaned_payment_entry", record_cancel)
  res = await client.post(URL)
  assert res.status_code == 409
  assert res.json()["error"]["code"] == "INVOICE_BOOK_CONFLICT"
  [(_, company_arg, user_arg, entry_arg, explanation)] = cancels
  assert (str(company_arg), str(user_arg)) == (str(company), str(user.id))
  assert isinstance(explanation, str) and explanation
  status = (await session.execute(text("SELECT status FROM journal_entries WHERE id = CAST(:j AS uuid)"), {"j": entry_arg})).scalar_one()
  assert status == "cancelled"


async def test_books_the_revenue_entry_and_links_it(
  client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, monkeypatch: pytest.MonkeyPatch
) -> None:
  await seed(session, company, user)
  calls: list[tuple[Any, ...]] = []
  real = book_service.create_invoice_journal_entry

  async def generate(*args: Any, **kwargs: Any) -> Any:
    calls.append(args)
    return await real(*args, **kwargs)

  monkeypatch.setattr(book_service, "create_invoice_journal_entry", generate)
  res = await client.post(URL)
  body = res.json()
  assert res.status_code == 200
  entry = await journal_entry_id(session)
  assert body["journal_entry_id"] == str(entry)
  assert body["data"]["journal_entry_id"] == str(entry)
  [(_, company_arg, user_arg, invoice_arg, entity_type, customer_name, options)] = calls
  # The posting port's event: a person booked the invoice with the Bokför step.
  assert options["posting"]()["link_basis"]["link_basis"] == "user_created"
  assert (str(company_arg), str(user_arg), str(invoice_arg["id"]), entity_type, customer_name) == (
    str(company),
    str(user.id),
    str(INVOICE_ID),
    "aktiebolag",
    "Kunden AB",
  )
  lines = (
    await session.execute(
      text("SELECT account_number, debit_amount, credit_amount FROM journal_entry_lines WHERE journal_entry_id = :j ORDER BY account_number"),
      {"j": entry},
    )
  ).all()
  assert [(a, float(d), float(c)) for a, d, c in lines] == [("1510", 12500.0, 0.0), ("2611", 0.0, 2500.0), ("3001", 0.0, 10000.0)]
  assert "warnings" not in body


async def test_links_the_delivered_pdf_to_the_deferred_journal_entry(client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User) -> None:
  await seed(session, company, user)
  document = await insert_document(session, company, user.id)
  await session.execute(
    text("""
      INSERT INTO invoice_deliveries (company_id, user_id, invoice_id, channel, status, to_addresses, subject, body_text, body_html,
                                      document_attachment_id, attachment_filename, attachment_content_type, attachment_sha256, sent_at)
      VALUES (:c, :u, :i, 'email', 'sent', ARRAY['kund@example.se'], 'Faktura', 'Hej', '<p>Hej</p>', :d, 'faktura.pdf',
              'application/pdf', :sha, now())
    """),
    {"c": company, "u": user.id, "i": INVOICE_ID, "d": document, "sha": "a" * 64},
  )
  res = await client.post(URL)
  assert res.status_code == 200
  entry = await journal_entry_id(session)
  linked = (await session.execute(text("SELECT journal_entry_id, link_basis FROM document_attachments WHERE id = :d"), {"d": document})).one()
  assert tuple(linked) == (entry, "system_derived")


async def test_warns_when_the_delivered_pdf_cannot_be_found(
  client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, monkeypatch: pytest.MonkeyPatch
) -> None:
  """The delivery history read failing books anyway, with the PDF_LINK_FAILED warning."""
  await seed(session, company, user)

  async def failing(*args: Any) -> DeliveredInvoiceDocument:
    return DeliveredInvoiceDocument(error=RpcError("delivery lookup failed", "08006"))

  monkeypatch.setattr(book_service, "delivered_invoice_document", failing)
  res = await client.post(URL)
  assert res.status_code == 200
  assert res.json()["warnings"] == [
    {"code": "PDF_LINK_FAILED", "message": "Fakturan bokfördes, men den arkiverade PDF-filen kunde inte kopplas till verifikationen."}
  ]
