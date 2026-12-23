"""Port of src/app/api/invoices/bulk-book/__tests__/route.test.ts (15): POST /invoices/bulk-book.

The TS mocked issueAndBookInvoice and bookInvoiceDeferred. Here both run for real (the F-number, the verifikat
through the engine, the archived PDF with the template as `render_spy`, the manual delivery), wrapped by `calls` so a
case can assert what was called with what; the one case that needs a refused issuance answers it from the wrapper.
"""

from datetime import UTC, date, datetime
from typing import Any
from uuid import UUID

import httpx
import pytest
from api.invoices import book_service
from api.invoices.issue_and_book import IssueResult
from api.models.user import User
from api.tests.fixtures.pg import insert_fiscal_period
from api.tests.invoicing.conftest import RenderSpy, insert_draft_entry, insert_invoice, upsert_settings
from api.tests.ledger.conftest import anonymous
from fastapi import FastAPI
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio

UUID_1 = UUID("11111111-1111-4111-8111-111111111111")
UUID_2 = UUID("22222222-2222-4222-8222-222222222222")
URL = "/invoices/bulk-book"


class Calls:
  def __init__(self) -> None:
    self.issue: list[dict[str, Any]] = []
    self.book: list[dict[str, Any]] = []
    self.issue_answers: list[IssueResult] = []


@pytest.fixture(autouse=True)
def _pdf_bytes(render_spy: RenderSpy) -> None:
  """The archive's magic-byte check reads a PDF header (the TS mocked the issuance, so no bytes were archived)."""
  render_spy.buffer = b"%PDF-1.4\n%fake-pdf\n"


@pytest.fixture
def calls(monkeypatch: pytest.MonkeyPatch, render_spy: RenderSpy) -> Calls:
  c = Calls()
  real_issue = book_service.issue_and_book_invoice
  real_book = book_service.book_invoice_deferred

  async def issue(session: AsyncSession, **kwargs: Any) -> Any:
    c.issue.append(kwargs)
    if c.issue_answers:
      return c.issue_answers.pop(0)
    return await real_issue(session, **kwargs)

  async def book(session: AsyncSession, **kwargs: Any) -> Any:
    c.book.append(kwargs)
    return await real_book(session, **kwargs)

  monkeypatch.setattr(book_service, "issue_and_book_invoice", issue)
  monkeypatch.setattr(book_service, "book_invoice_deferred", book)
  return c


async def settings(session: AsyncSession, company: UUID, user: User, **values: Any) -> None:
  """makeCompanySettings({accounting_method: 'accrual', entity_type: 'aktiebolag'}) with a bankgiro and VAT number, so
  an issued draft passes the payment-account and seller-VAT guards; and the open 2026 fiscal period."""
  await upsert_settings(
    session,
    company,
    user.id,
    **{
      "accounting_method": "accrual",
      "entity_type": "aktiebolag",
      "company_name": "Säljare AB",
      "bankgiro": "5050-1055",
      "vat_registered": True,
      "vat_number": "SE556012579001",
      **values,
    },
  )
  await insert_fiscal_period(session, user.id, company)


async def draft(session: AsyncSession, company: UUID, user: User, invoice_id: UUID, **columns: Any) -> None:
  """makeDraft(id): a draft invoice to 'Kunden AB' with one 25 % row."""
  customer = (
    await session.execute(text("INSERT INTO customers (user_id, company_id, name) VALUES (:u, :c, 'Kunden AB') RETURNING id"), {"u": user.id, "c": company})
  ).scalar_one()
  await insert_invoice(session, company, user.id, id=invoice_id, customer_id=customer, **{"status": "draft", "invoice_date": date(2026, 5, 1), **columns})
  await session.execute(
    text("""
      INSERT INTO invoice_items (invoice_id, sort_order, description, quantity, unit, unit_price, line_total, vat_rate, vat_amount)
      VALUES (:i, 0, 'Konsult', 1, 'st', 10000, 10000, 25, 2500)
    """),
    {"i": invoice_id},
  )


async def invoice(session: AsyncSession, invoice_id: UUID) -> dict[str, Any]:
  return dict((await session.execute(text("SELECT * FROM invoices WHERE id = :i"), {"i": invoice_id})).mappings().one())


async def test_returns_401_when_not_authenticated(app: FastAPI, company: UUID) -> None:
  assert (await anonymous(app, "POST", URL, json={"ids": [str(UUID_1)]})).status_code == 401


async def test_returns_400_for_an_invalid_body(client: httpx.AsyncClient, company: UUID, calls: Calls) -> None:
  res = await client.post(URL, json={"ids": []})
  assert res.status_code == 400
  assert calls.issue == []


async def test_returns_400_for_non_uuid_ids(client: httpx.AsyncClient, company: UUID) -> None:
  assert (await client.post(URL, json={"ids": ["not-a-uuid"]})).status_code == 400


async def test_rejects_the_whole_batch_under_kontantmetoden(client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, calls: Calls) -> None:
  await settings(session, company, user, accounting_method="cash")
  await draft(session, company, user, UUID_1)
  res = await client.post(URL, json={"ids": [str(UUID_1)]})
  assert res.status_code == 400
  assert res.json()["error"]["code"] == "INVOICE_BOOK_CASH_METHOD"
  assert (calls.issue, calls.book) == ([], [])


async def test_reports_unknown_ids_as_per_item_invoice_not_found_failures(
  client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, calls: Calls
) -> None:
  await settings(session, company, user)
  res = await client.post(URL, json={"ids": [str(UUID_1)]})
  body = res.json()
  assert res.status_code == 200
  [item] = body["data"]["results"]
  assert (item["id"], item["status"], item["error_code"]) == (str(UUID_1), "failed", "INVOICE_NOT_FOUND")
  assert "hittas" in item["error"]
  assert body["data"]["summary"] == {"total": 1, "booked": 0, "failed": 1}


async def test_issues_and_books_drafts_via_issue_and_book_invoice(
  client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, calls: Calls
) -> None:
  await settings(session, company, user)
  await draft(session, company, user, UUID_1)
  res = await client.post(URL, json={"ids": [str(UUID_1)]})
  body = res.json()
  assert res.status_code == 200
  [call] = calls.issue
  assert (str(call["company_id"]), str(call["user_id"]), str(call["invoice"]["id"])) == (str(company), str(user.id), str(UUID_1))
  # No email path and no custom lines from bulk.
  assert "custom_lines" not in call
  row = await invoice(session, UUID_1)
  assert row["status"] == "sent"
  assert row["invoice_number"]
  assert body["data"]["results"] == [{"id": str(UUID_1), "status": "booked", "journal_entry_id": str(row["journal_entry_id"])}]
  assert body["data"]["summary"] == {"total": 1, "booked": 1, "failed": 0}
  delivery = (await session.execute(text("SELECT channel, status FROM invoice_deliveries WHERE invoice_id = :i"), {"i": UUID_1})).one()
  assert tuple(delivery) == ("manual", "marked_sent")
  # The issued invoice's PDF is archived as underlag on its verifikat.
  archived = (await session.execute(text("SELECT journal_entry_id FROM document_attachments WHERE company_id = :c"), {"c": company})).scalars().all()
  assert archived == [row["journal_entry_id"]]


async def test_rejects_drafts_per_item_under_deferred_booking_without_issuing_them(
  client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, calls: Calls
) -> None:
  await settings(session, company, user, defer_invoice_booking=True)
  await draft(session, company, user, UUID_1)
  await draft(session, company, user, UUID_2, status="sent", invoice_number="1002")
  res = await client.post(URL, json={"ids": [str(UUID_1), str(UUID_2)]})
  body = res.json()
  assert res.status_code == 200
  # The draft is never touched: no issuance side effects at all.
  assert calls.issue == []
  first, second = body["data"]["results"]
  assert (first["id"], first["status"], first["error_code"]) == (str(UUID_1), "failed", "INVOICE_BOOK_DEFERRED_DRAFT")
  assert "separat steg" in first["error"]
  assert second == {"id": str(UUID_2), "status": "booked", "journal_entry_id": str((await invoice(session, UUID_2))["journal_entry_id"])}
  assert body["data"]["summary"] == {"total": 2, "booked": 1, "failed": 1}
  assert (await invoice(session, UUID_1))["invoice_number"] is None


async def test_processes_duplicated_ids_exactly_once(client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, calls: Calls) -> None:
  await settings(session, company, user)
  await draft(session, company, user, UUID_1)
  res = await client.post(URL, json={"ids": [str(UUID_1), str(UUID_1)]})
  body = res.json()
  assert res.status_code == 200
  assert len(calls.issue) == 1
  assert body["data"]["results"] == [{"id": str(UUID_1), "status": "booked", "journal_entry_id": str((await invoice(session, UUID_1))["journal_entry_id"])}]
  assert body["data"]["summary"] == {"total": 1, "booked": 1, "failed": 0}
  assert (await session.execute(text("SELECT count(*) FROM journal_entries WHERE company_id = :c"), {"c": company})).scalar_one() == 1


async def test_books_sent_unbooked_invoices_via_book_invoice_deferred(
  client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, calls: Calls
) -> None:
  await settings(session, company, user)
  await draft(session, company, user, UUID_1, status="sent", invoice_number="1001")
  res = await client.post(URL, json={"ids": [str(UUID_1)]})
  body = res.json()
  assert res.status_code == 200
  [call] = calls.book
  assert (str(call["invoice"]["id"]), call["entity_type"]) == (str(UUID_1), "aktiebolag")
  assert calls.issue == []
  assert body["data"]["results"] == [{"id": str(UUID_1), "status": "booked", "journal_entry_id": str((await invoice(session, UUID_1))["journal_entry_id"])}]


async def test_skips_already_booked_sent_invoices_without_touching_the_engine(
  client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, calls: Calls
) -> None:
  await settings(session, company, user)
  await draft(session, company, user, UUID_1, status="sent", invoice_number="1001")
  entry = await insert_draft_entry(session, company, user.id, source_id=UUID_1)
  await session.execute(text("UPDATE invoices SET journal_entry_id = :j WHERE id = :i"), {"j": entry, "i": UUID_1})
  res = await client.post(URL, json={"ids": [str(UUID_1)]})
  [item] = res.json()["data"]["results"]
  assert (item["status"], item["error_code"]) == ("failed", "INVOICE_BOOK_ALREADY_BOOKED")
  assert calls.book == []


async def test_rejects_a_credit_note_imported_without_a_link_per_item_before_anything_is_issued(
  client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, calls: Calls
) -> None:
  await settings(session, company, user)
  await draft(session, company, user, UUID_1, total=-500)
  res = await client.post(URL, json={"ids": [str(UUID_1)]})
  [item] = res.json()["data"]["results"]
  assert (item["id"], item["status"], item["error_code"]) == (str(UUID_1), "failed", "INVOICE_BOOK_NOT_BOOKABLE")
  assert calls.issue == []


async def test_rejects_credit_notes_and_non_invoice_document_types_per_item(
  client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, calls: Calls
) -> None:
  await settings(session, company, user)
  original = await insert_invoice(session, company, user.id, status="credited", invoice_number="1000")
  await draft(session, company, user, UUID_1, credited_invoice_id=original)
  await draft(session, company, user, UUID_2, document_type="proforma")
  res = await client.post(URL, json={"ids": [str(UUID_1), str(UUID_2)]})
  results = res.json()["data"]["results"]
  assert [(r["id"], r["status"], r["error_code"]) for r in results] == [
    (str(UUID_1), "failed", "INVOICE_BOOK_NOT_BOOKABLE"),
    (str(UUID_2), "failed", "INVOICE_BOOK_NOT_BOOKABLE"),
  ]
  assert calls.issue == []


async def test_rejects_paid_invoices_per_item_with_invoice_book_invalid_status(
  client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, calls: Calls
) -> None:
  await settings(session, company, user)
  await draft(
    session, company, user, UUID_1, status="paid", invoice_number="1001", paid_amount=12500, remaining_amount=0, paid_at=datetime(2026, 5, 9, tzinfo=UTC)
  )
  res = await client.post(URL, json={"ids": [str(UUID_1)]})
  [item] = res.json()["data"]["results"]
  assert (item["status"], item["error_code"]) == ("failed", "INVOICE_BOOK_INVALID_STATUS")


async def test_fails_a_draft_in_a_locked_period_per_item_before_it_is_issued(
  client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, calls: Calls
) -> None:
  await settings(session, company, user, bookkeeping_locked_through=date(2099, 12, 31))
  await draft(session, company, user, UUID_1)
  res = await client.post(URL, json={"ids": [str(UUID_1)]})
  assert res.status_code == 200
  [item] = res.json()["data"]["results"]
  assert (item["id"], item["status"], item["error_code"]) == (str(UUID_1), "failed", "PERIOD_LOCKED")
  assert calls.issue == []
  assert (await invoice(session, UUID_1))["invoice_number"] is None


async def test_continues_past_failures_and_reports_a_mixed_summary(
  client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, calls: Calls
) -> None:
  await settings(session, company, user)
  await draft(session, company, user, UUID_1)
  await draft(session, company, user, UUID_2)
  calls.issue_answers.append(IssueResult(ok=False, error_code="INVOICE_MARK_SENT_RACE"))
  res = await client.post(URL, json={"ids": [str(UUID_1), str(UUID_2)]})
  body = res.json()
  assert res.status_code == 200
  assert len(calls.issue) == 2
  first, second = body["data"]["results"]
  assert (first["id"], first["status"], first["error_code"]) == (str(UUID_1), "failed", "INVOICE_MARK_SENT_RACE")
  # Per-item errors are Swedish user strings, never raw codes.
  assert isinstance(first["error"], str) and first["error"] != "INVOICE_MARK_SENT_RACE"
  assert second == {"id": str(UUID_2), "status": "booked", "journal_entry_id": str((await invoice(session, UUID_2))["journal_entry_id"])}
  assert body["data"]["summary"] == {"total": 2, "booked": 1, "failed": 1}
