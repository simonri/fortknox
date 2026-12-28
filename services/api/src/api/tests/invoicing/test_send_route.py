"""Port of src/app/api/invoices/[id]/send/__tests__/route.test.ts (45 cases, each it.each row counted): POST
/invoices/{id}/send.

The TS queued the Supabase reads and mocked react-pdf, the email service, the tracked delivery, the journal generator,
the accrual schedules, issueCreditNote and the document service. Here the rows are real: the F-number, the reserved
and captured delivery, the archived PDF, the verifikat through the engine and the credit note's issuance all run
against the database. The email service is `email_service` (getEmailService's mock), the sender lookup answers None
as resolveInvoiceSender's mock did, and the template is `render_spy`. A case that needs a failure injects it at the
seam the TS's mock stood for (the generator, the reservation, the tracked send, a concurrent status flip).
"""

from datetime import date
from typing import Any
from uuid import UUID

import httpx
import pytest
from api.bookkeeping import document_service
from api.dimensions.errors import MandatoryDimensionMissingError
from api.events.bus import event_bus
from api.invoices import issue_and_book, numbering, send_endpoints
from api.mailer.service import SendEmailResult
from api.models.user import User
from api.tests.fixtures.pg import insert_fiscal_period
from api.tests.invoicing.conftest import FakeEmailService, RenderSpy, insert_customer, insert_invoice, refuse, set_role, upsert_settings
from api.tests.ledger.conftest import anonymous
from fastapi import FastAPI
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio

INVOICE_ID = UUID("61111111-1111-4111-8111-111111111111")
CREDIT_ID = UUID("63333333-3333-4333-8333-333333333333")
URL = f"/invoices/{INVOICE_ID}/send"
CREDIT_URL = f"/invoices/{CREDIT_ID}/send"


@pytest.fixture(autouse=True)
def _pdf_bytes(render_spy: RenderSpy) -> None:
  """The archive's magic-byte check reads a PDF header (the TS mocked the document service, so its bytes were never
  read)."""
  render_spy.buffer = b"%PDF-1.4\n%fake-pdf\n"


@pytest.fixture(autouse=True)
def _no_sender(monkeypatch: pytest.MonkeyPatch) -> None:
  async def resolve(session: Any, company_id: Any, company_name: Any) -> None:
    return None

  monkeypatch.setattr(send_endpoints, "resolve_invoice_sender", resolve)


@pytest.fixture
def emitted(monkeypatch: pytest.MonkeyPatch) -> list[str]:
  """vi.spyOn(eventBus, 'emit'): the event types emitted, the real handlers still run."""
  types: list[str] = []
  real_emit = event_bus.emit

  async def emit(evt: Any, **kwargs: Any) -> Any:
    types.append(evt.type if hasattr(evt, "type") else type(evt).__name__)
    return await real_emit(evt, **kwargs)

  monkeypatch.setattr(event_bus, "emit", emit)
  return types


@pytest.fixture
def numbers(monkeypatch: pytest.MonkeyPatch) -> list[Any]:
  """mockSupabase.rpc('generate_invoice_number', ...): each call recorded, the real allocation run."""
  calls: list[Any] = []
  real = numbering.generate_invoice_number

  async def generate(session: AsyncSession, company_id: Any, invoice_id: Any, document_type: str) -> Any:
    calls.append({"p_company_id": str(company_id), "p_invoice_id": str(invoice_id), "p_document_type": document_type})
    return await real(session, company_id, invoice_id, document_type)

  monkeypatch.setattr(numbering, "generate_invoice_number", generate)
  return calls


@pytest.fixture
def journal(monkeypatch: pytest.MonkeyPatch) -> list[Any]:
  """mockCreateInvoiceJournalEntry: each call recorded (the invoice as it was handed over), the real generator run."""
  calls: list[Any] = []
  real = issue_and_book.create_invoice_journal_entry

  async def create(session: AsyncSession, *args: Any) -> Any:
    calls.append(args)
    return await real(session, *args)

  monkeypatch.setattr(issue_and_book, "create_invoice_journal_entry", create)
  return calls


def failing(error: Exception) -> Any:
  async def fail(*args: Any, **kwargs: Any) -> Any:
    raise error

  return fail


async def seed(
  session: AsyncSession,
  company: UUID,
  user: User,
  *,
  settings: dict[str, Any] | None = None,
  customer: dict[str, Any] | None = None,
  period: bool = True,
  **invoice: Any,
) -> UUID:
  """makeCompanySettings({accounting_method: 'accrual', bankgiro: '123-4567'}), makeCustomer({id: 'cust-1', email:
  'kund@test.se'}) and the draft F-2024001 with its Consulting row (10 tim x 1 000, 25 % moms, 2024-06-15)."""
  await upsert_settings(
    session,
    company,
    user.id,
    **{
      "company_name": "Test Firma",
      "accounting_method": "accrual",
      "entity_type": "enskild_firma",
      "bankgiro": "123-4567",
      "vat_registered": True,
      "vat_number": "SE556012579001",
      **(settings or {}),
    },
  )
  if period:
    await insert_fiscal_period(session, user.id, company, period_start=date(2024, 1, 1), period_end=date(2024, 12, 31), name="2024")
  customer_id = await insert_customer(session, company, user.id, "Test AB", **{"email": "kund@test.se", **(customer or {})})
  invoice_id = invoice.pop("id", INVOICE_ID)
  if "customer_id" in invoice:
    customer_id = invoice.pop("customer_id")
  await insert_invoice(
    session,
    company,
    user.id,
    id=invoice_id,
    customer_id=customer_id,
    **{"status": "draft", "invoice_number": "F-2024001", "invoice_date": date(2024, 6, 15), "due_date": date(2024, 7, 15), **invoice},
  )
  await session.execute(
    text("""
      INSERT INTO invoice_items (invoice_id, sort_order, description, quantity, unit, unit_price, line_total, vat_rate, vat_amount)
      VALUES (:i, 0, 'Consulting', 10, 'tim', 1000, 10000, 25, 2500)
    """),
    {"i": invoice_id},
  )
  return customer_id


async def seed_credit(session: AsyncSession, company: UUID, user: User, *, status: str = "draft", period: bool = True) -> None:
  """The original F-2024001 (sent, booked through its own send flow's generator) and its credit note KR-F-2024001."""
  customer = await seed(session, company, user, period=period)
  if period:
    invoice = await issue_and_book_original(session, company, user)
    assert invoice["journal_entry_id"] is not None
  else:
    await session.execute(text("UPDATE invoices SET status = 'sent' WHERE id = :i"), {"i": INVOICE_ID})
  await insert_invoice(
    session,
    company,
    user.id,
    id=CREDIT_ID,
    customer_id=customer,
    status=status,
    invoice_number="KR-F-2024001",
    invoice_date=date(2024, 6, 15),
    due_date=date(2024, 7, 15),
    credited_invoice_id=INVOICE_ID,
    subtotal=-10000,
    vat_amount=-2500,
    total=-12500,
  )
  await session.execute(
    text("""
      INSERT INTO invoice_items (invoice_id, sort_order, description, quantity, unit, unit_price, line_total, vat_rate, vat_amount)
      VALUES (:i, 0, 'Consulting', -10, 'tim', 1000, -10000, 25, -2500)
    """),
    {"i": CREDIT_ID},
  )


async def issue_and_book_original(session: AsyncSession, company: UUID, user: User) -> dict[str, Any]:
  from api.invoices.rows import select_invoice_with_customer_and_items, select_one

  invoice = await select_invoice_with_customer_and_items(session, str(INVOICE_ID), company)
  settings = await select_one(session, "SELECT * FROM company_settings WHERE company_id = CAST(:c AS uuid)", {"c": str(company)})
  assert invoice is not None and settings is not None
  result = await issue_and_book.mark_invoice_sent_and_book(session, company_id=company, user_id=user.id, invoice=invoice, settings=settings)
  assert result.ok
  return await row(session)


async def row(session: AsyncSession, invoice_id: UUID = INVOICE_ID) -> dict[str, Any]:
  return dict((await session.execute(text("SELECT * FROM invoices WHERE id = :i"), {"i": invoice_id})).mappings().one())


async def posted_entries(session: AsyncSession, company: UUID) -> list[dict[str, Any]]:
  rows = await session.execute(
    text("SELECT id, source_type, source_id FROM journal_entries WHERE company_id = :c AND status = 'posted' ORDER BY created_at"), {"c": company}
  )
  return [dict(r) for r in rows.mappings().all()]


async def deliveries(session: AsyncSession, invoice_id: UUID = INVOICE_ID) -> list[dict[str, Any]]:
  rows = await session.execute(text("SELECT channel, status FROM invoice_deliveries WHERE invoice_id = :i ORDER BY created_at"), {"i": invoice_id})
  return [dict(r) for r in rows.mappings().all()]


async def documents(session: AsyncSession, company: UUID) -> list[dict[str, Any]]:
  rows = await session.execute(
    text("SELECT id, file_name, journal_entry_id, upload_source FROM document_attachments WHERE company_id = :c ORDER BY created_at"), {"c": company}
  )
  return [dict(r) for r in rows.mappings().all()]


async def link_basis(session: AsyncSession, document_id: Any) -> str | None:
  return (await session.execute(text("SELECT link_basis FROM document_attachments WHERE id = :d"), {"d": document_id})).scalar_one()


def code(res: httpx.Response) -> str:
  return res.json()["error"]["code"]


async def test_returns_401_when_not_authenticated(app: FastAPI, company: UUID, email_service: FakeEmailService) -> None:
  res = await anonymous(app, "POST", URL)
  assert res.status_code == 401
  assert email_service.sent == []


async def test_returns_503_when_the_email_service_is_not_configured(client: httpx.AsyncClient, company: UUID, email_service: FakeEmailService) -> None:
  email_service.configured = False
  assert (await client.post(URL)).status_code == 503


async def test_returns_404_when_the_invoice_is_not_found(client: httpx.AsyncClient, company: UUID, email_service: FakeEmailService) -> None:
  res = await client.post(URL)
  assert res.status_code == 404
  assert code(res) == "INVOICE_PAID_NOT_FOUND"


async def test_returns_400_when_the_invoice_is_cancelled(
  client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, email_service: FakeEmailService
) -> None:
  await seed(session, company, user, status="cancelled", invoice_number="F-2026001")
  res = await client.post(URL)
  assert res.status_code == 400
  assert code(res) == "INVOICE_SEND_CANCELLED"


@pytest.mark.parametrize("issued_status", ["sent", "paid", "overdue", "partially_paid", "credited"])
async def test_returns_409_and_posts_no_journal_entry_when_the_invoice_is_issued(
  client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, email_service: FakeEmailService, journal: list[Any], issued_status: str
) -> None:
  await seed(session, company, user, status=issued_status)
  res = await client.post(URL)
  assert res.status_code == 409
  assert code(res) == "INVOICE_ALREADY_SENT"
  assert email_service.sent == []
  assert journal == []


async def test_stops_before_the_email_when_a_concurrent_request_issued_the_invoice_first(
  client: httpx.AsyncClient,
  session: AsyncSession,
  company: UUID,
  user: User,
  email_service: FakeEmailService,
  journal: list[Any],
  emitted: list[str],
  monkeypatch: pytest.MonkeyPatch,
) -> None:
  await seed(session, company, user)
  real = send_endpoints.mark_invoice_sent_and_book

  async def concurrent(session_: AsyncSession, **kwargs: Any) -> Any:
    # Another request flipped the row first: the optimistic-locked flip matches no row.
    await session_.execute(text("UPDATE invoices SET status = 'sent' WHERE id = :i"), {"i": INVOICE_ID})
    return await real(session_, **kwargs)

  monkeypatch.setattr(send_endpoints, "mark_invoice_sent_and_book", concurrent)
  res = await client.post(URL)
  assert res.status_code == 409
  assert code(res) == "INVOICE_ALREADY_SENT"
  assert email_service.sent == []
  assert journal == []
  assert "invoice.sent" not in emitted


async def test_stops_before_the_email_when_the_status_flip_errors(
  client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, email_service: FakeEmailService, journal: list[Any]
) -> None:
  await seed(session, company, user)
  async with refuse(session, "invoices", "UPDATE OF status"):
    res = await client.post(URL)
  assert res.status_code == 500
  assert code(res) == "INVOICE_MARK_SENT_STATUS_FAILED"
  assert email_service.sent == []
  assert journal == []
  assert (await row(session))["status"] == "draft"


async def test_returns_400_when_the_customer_has_no_email(
  client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, email_service: FakeEmailService
) -> None:
  await seed(session, company, user, customer={"email": None})
  res = await client.post(URL)
  assert res.status_code == 400
  assert code(res) == "INVOICE_SEND_NO_CUSTOMER_EMAIL"


async def test_returns_409_invoice_customer_missing_for_a_draft_whose_customer_was_deleted(
  client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, email_service: FakeEmailService
) -> None:
  await seed(session, company, user, customer_id=None)
  before = await row(session)
  res = await client.post(URL)
  assert res.status_code == 409
  assert code(res) == "INVOICE_CUSTOMER_MISSING"
  assert "Fakturan saknar kund" in res.json()["error"]["message"]
  assert email_service.sent == []
  assert await row(session) == before


async def test_returns_400_when_the_stored_customer_email_is_malformed(
  client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, email_service: FakeEmailService
) -> None:
  await seed(session, company, user, customer={"email": "not-an-email"})
  res = await client.post(URL)
  assert res.status_code == 400
  assert code(res) == "INVOICE_SEND_NO_CUSTOMER_EMAIL"
  assert await deliveries(session) == []
  assert email_service.sent == []


async def test_returns_404_when_the_company_settings_are_not_found(
  client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, email_service: FakeEmailService
) -> None:
  await seed(session, company, user)
  await session.execute(text("DELETE FROM company_settings WHERE company_id = :c"), {"c": company})
  res = await client.post(URL)
  assert res.status_code == 404
  assert code(res) == "INVOICE_SEND_COMPANY_SETTINGS_MISSING"


@pytest.mark.parametrize("currency", ["SEK", "EUR"])
async def test_does_not_allocate_a_number_or_send_without_a_matching_payment_account(
  client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, email_service: FakeEmailService, currency: str
) -> None:
  await seed(
    session,
    company,
    user,
    settings={
      "invoice_payment_accounts": "{}",
      "clearing_number": None,
      "account_number": None,
      "bankgiro": None,
      "plusgiro": None,
      "swish": None,
      "iban": None,
    },
    invoice_number=None,
    currency=currency,
  )
  res = await client.post(URL)
  assert res.status_code == 400
  assert code(res) == "INVOICE_SEND_PAYMENT_ACCOUNT_MISSING"
  assert await deliveries(session) == []
  assert (await row(session))["invoice_number"] is None
  assert email_service.sent == []


async def test_does_not_allocate_a_number_or_send_when_the_registered_company_has_no_vat_number(
  client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, email_service: FakeEmailService
) -> None:
  await seed(session, company, user, settings={"vat_registered": True, "vat_number": None}, invoice_number=None)
  res = await client.post(URL)
  assert res.status_code == 400
  assert code(res) == "INVOICE_SEND_VAT_NUMBER_MISSING"
  assert "details" not in res.json()["error"]
  assert await deliveries(session) == []
  assert email_service.sent == []


async def test_rejects_custom_recipients_from_a_non_admin_company_member_before_allocation(
  client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, email_service: FakeEmailService
) -> None:
  await seed(session, company, user)
  await set_role(session, company, user.id, "member")
  res = await client.post(URL, json={"additional_cc": ["external@test.se"]})
  assert res.status_code == 403
  assert code(res) == "FORBIDDEN"
  assert await deliveries(session) == []
  assert email_service.sent == []


async def test_rejects_a_custom_recipient_collision_before_allocation(
  client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, email_service: FakeEmailService
) -> None:
  await seed(session, company, user)
  await set_role(session, company, user.id, "admin")
  res = await client.post(URL, json={"additional_cc": ["KUND@test.se"]})
  assert res.status_code == 400
  assert code(res) == "VALIDATION_ERROR"
  collisions = res.json()["error"]["details"]["collisions"]
  assert [c["conflicts_with"] for c in collisions] == ["to"]
  assert await deliveries(session) == []
  assert email_service.sent == []


async def test_rejects_a_combined_recipient_set_over_the_limit_before_allocation(
  client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, email_service: FakeEmailService, numbers: list[Any]
) -> None:
  fixed = [f"fixed-{index}@test.se" for index in range(19)]
  await seed(session, company, user, settings={"invoice_email_cc_addresses": fixed, "invoice_email_bcc_addresses": []}, invoice_number=None)
  await set_role(session, company, user.id, "admin")
  res = await client.post(URL, json={"additional_bcc": ["archive@test.se"]})
  assert res.status_code == 400
  assert code(res) == "INVOICE_SEND_TOO_MANY_RECIPIENTS"
  assert res.json()["error"]["details"]["recipient_count"] == 21
  assert await deliveries(session) == []
  assert numbers == []
  assert email_service.sent == []


async def test_rejects_fixed_routing_over_the_total_limit_without_a_custom_recipient_role_query(
  client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, email_service: FakeEmailService
) -> None:
  fixed = [f"fixed-{index}@test.se" for index in range(19)]
  await seed(
    session, company, user, settings={"email": "legacy@test.se", "invoice_email_cc_addresses": fixed, "invoice_email_bcc_addresses": ["archive@test.se"]}
  )
  # A plain member: a role query would answer 403, so the 400 proves none ran for fixed routing.
  await set_role(session, company, user.id, "member")
  res = await client.post(URL)
  assert res.status_code == 400
  assert code(res) == "INVOICE_SEND_TOO_MANY_RECIPIENTS"
  assert res.json()["error"]["details"]["recipient_count"] == 21
  assert await deliveries(session) == []
  assert email_service.sent == []


async def test_sends_the_invoice_email_issues_it_and_books_it_for_accrual(
  client: httpx.AsyncClient,
  session: AsyncSession,
  company: UUID,
  user: User,
  email_service: FakeEmailService,
  journal: list[Any],
  emitted: list[str],
  monkeypatch: pytest.MonkeyPatch,
) -> None:
  await seed(session, company, user, settings={"invoice_email_cc_addresses": ["fixed-copy@test.se"], "invoice_email_bcc_addresses": ["fixed-archive@test.se"]})
  booked_at_send: list[int] = []
  real_send = email_service.send_email

  async def send(options: Any) -> Any:
    # Issued and booked BEFORE the email leaves (the one issue ordering).
    booked_at_send.append(len(await posted_entries(session, company)))
    return await real_send(options)

  monkeypatch.setattr(email_service, "send_email", send)
  res = await client.post(URL, json={"additional_cc": ["case-owner@test.se"], "additional_bcc": ["extra-archive@test.se"]})
  body = res.json()
  assert res.status_code == 200
  assert body["success"] is True
  assert body["messageId"] == "msg-1"
  assert body["recipient_counts"] == {"to": 1, "cc": 2}
  assert body["message"] == "Fakturan har skickats till kund@test.se"
  assert res.headers["cache-control"] == "private, no-store"
  [sent] = email_service.sent
  assert sent.to == ["kund@test.se"]
  assert sent.cc == ["fixed-copy@test.se", "case-owner@test.se"]
  assert sent.bcc == ["fixed-archive@test.se", "extra-archive@test.se"]
  # No company email and no configured reply address: the sender is the Reply-To.
  assert sent.reply_to == user.email
  assert "F-2024001" in sent.subject
  [args] = journal
  assert (args[0], args[1], str(args[2]["id"]), args[3], args[4]) == (company, user.id, str(INVOICE_ID), "enskild_firma", "Test AB")
  assert booked_at_send == [1]
  invoice = await row(session)
  assert invoice["status"] == "sent"
  assert body["deliveryId"] is not None
  [document] = await documents(session, company)
  assert document["journal_entry_id"] == invoice["journal_entry_id"]
  assert await link_basis(session, document["id"]) == "system_derived"
  assert await deliveries(session) == [{"channel": "email", "status": "sent"}]
  assert "invoice.sent" in emitted


async def test_issues_and_books_a_credit_note_draft_through_the_email_send_flow(
  client: httpx.AsyncClient,
  session: AsyncSession,
  company: UUID,
  user: User,
  email_service: FakeEmailService,
  render_spy: RenderSpy,
  journal: list[Any],
  emitted: list[str],
) -> None:
  await seed_credit(session, company, user)
  journal.clear()
  res = await client.post(CREDIT_URL)
  body = res.json()
  assert res.status_code == 200
  assert body["success"] is True
  assert "Kreditfakturan har skickats" in body["message"]
  credit = await row(session, CREDIT_ID)
  assert credit["status"] == "sent"
  assert (await row(session))["status"] == "credited"
  # One transaction, so created_at ties and gives the two entries no order.
  entries = sorted(await posted_entries(session, company), key=lambda e: e["source_type"])
  assert [e["source_type"] for e in entries] == ["credit_note", "invoice_created"]
  assert credit["journal_entry_id"] == entries[0]["id"]
  assert journal == []
  assert render_spy.last.original_invoice_number == "F-2024001"
  [sent] = email_service.sent
  assert [a.filename for a in sent.attachments] == ["Test Firma x Test AB Kreditfaktura nr KR-F-2024001 20240615.pdf"]
  assert "invoice.sent" not in emitted


async def test_does_not_email_a_credit_note_when_its_bookkeeping_cannot_be_completed(
  client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, email_service: FakeEmailService
) -> None:
  # No fiscal period covers the credit note's date: the reversing verifikat cannot be posted.
  await seed_credit(session, company, user, period=False)
  res = await client.post(CREDIT_URL)
  assert res.status_code == 500
  assert email_service.sent == []
  assert (await row(session, CREDIT_ID))["status"] == "draft"


async def test_retries_delivery_for_an_already_issued_credit_note_after_provider_failure(
  client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, email_service: FakeEmailService
) -> None:
  await seed_credit(session, company, user)
  email_service.result = SendEmailResult(success=False, error="SMTP error", provider="resend")
  failed = await client.post(CREDIT_URL)
  assert failed.status_code == 502
  issued = await row(session, CREDIT_ID)
  assert issued["status"] == "sent"
  assert issued["journal_entry_id"] is not None
  assert (await row(session))["status"] == "credited"

  email_service.sent.clear()
  email_service.result = SendEmailResult(success=True, message_id="retry-message-1", provider="resend")
  res = await client.post(CREDIT_URL)
  assert res.status_code == 200
  assert len(email_service.sent) == 1
  # Issued once: the retry re-reads the credit note's verifikat instead of posting a second one.
  # created_at ties within the test's one transaction, so the entries come in no order.
  assert sorted(e["source_type"] for e in await posted_entries(session, company)) == ["credit_note", "invoice_created"]
  assert (await row(session, CREDIT_ID))["journal_entry_id"] == issued["journal_entry_id"]


async def test_skips_the_journal_entry_for_the_cash_method(
  client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, email_service: FakeEmailService, journal: list[Any]
) -> None:
  await seed(session, company, user, settings={"accounting_method": "cash"})
  res = await client.post(URL)
  assert res.status_code == 200
  assert res.json()["success"] is True
  assert journal == []
  assert await posted_entries(session, company) == []


async def test_never_emails_an_invoice_whose_verifikat_the_engine_refuses(
  client: httpx.AsyncClient,
  session: AsyncSession,
  company: UUID,
  user: User,
  email_service: FakeEmailService,
  emitted: list[str],
  monkeypatch: pytest.MonkeyPatch,
) -> None:
  await seed(session, company, user)
  refusal = MandatoryDimensionMissingError([{"account_number": "3001", "sie_dim_no": "6", "dimension_name": "Projekt"}])
  monkeypatch.setattr(issue_and_book, "create_invoice_journal_entry", failing(refusal))
  res = await client.post(URL)
  assert res.status_code == 400
  error = res.json()["error"]
  assert error["code"] == "MANDATORY_DIMENSION_MISSING"
  assert error["details"]["violations"][0]["account_number"] == "3001"
  assert email_service.sent == []
  assert (await row(session))["status"] == "draft"
  assert "invoice.sent" not in emitted


async def test_an_unexpected_booking_failure_also_stops_the_send_and_keeps_the_draft(
  client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, email_service: FakeEmailService, monkeypatch: pytest.MonkeyPatch
) -> None:
  await seed(session, company, user)
  monkeypatch.setattr(issue_and_book, "create_invoice_journal_entry", failing(RuntimeError("socket hang up")))
  res = await client.post(URL)
  assert res.status_code == 500
  assert code(res) == "INVOICE_MARK_SENT_BOOK_FAILED"
  assert email_service.sent == []
  assert (await row(session))["status"] == "draft"


async def test_assigns_an_invoice_number_when_sending_a_draft_with_no_number(
  client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, email_service: FakeEmailService, numbers: list[Any], journal: list[Any]
) -> None:
  await seed(session, company, user, invoice_number=None)
  res = await client.post(URL)
  assert res.status_code == 200
  assert res.json()["success"] is True
  assert numbers == [{"p_company_id": str(company), "p_invoice_id": str(INVOICE_ID), "p_document_type": "invoice"}]
  assigned = (await row(session))["invoice_number"]
  assert assigned
  # The journal entry sees the freshly assigned number.
  [args] = journal
  assert args[2]["invoice_number"] == assigned


async def test_does_not_reassign_the_number_when_the_draft_already_has_one(
  client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, email_service: FakeEmailService, numbers: list[Any]
) -> None:
  await seed(session, company, user)
  res = await client.post(URL)
  assert res.status_code == 200
  assert numbers == []
  assert (await row(session))["invoice_number"] == "F-2024001"


async def test_does_not_consume_an_invoice_number_when_the_preflight_render_fails(
  client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, email_service: FakeEmailService, render_spy: RenderSpy, numbers: list[Any]
) -> None:
  await seed(session, company, user, invoice_number=None)
  render_spy.fail = RuntimeError("PDF render exploded")
  res = await client.post(URL)
  assert res.status_code == 500
  assert code(res) == "INVOICE_SEND_PDF_RENDER_FAILED"
  assert numbers == []
  assert (await row(session))["invoice_number"] is None
  assert email_service.sent == []


async def test_an_email_that_fails_after_issuing_leaves_the_invoice_issued_and_booked_and_archives_its_underlag(
  client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, email_service: FakeEmailService
) -> None:
  await seed(session, company, user)
  email_service.result = SendEmailResult(success=False, error="SMTP error", provider="resend")
  res = await client.post(URL)
  error = res.json()["error"]
  # No provider text leaks, and no "try again": the verifikat is posted, so the invoice is delivered by hand instead.
  assert res.status_code == 502
  assert error["code"] == "INVOICE_SEND_ISSUED_NOT_DELIVERED"
  assert "SMTP" not in error["message"]
  invoice = await row(session)
  assert invoice["status"] == "sent"
  assert error["details"]["journal_entry_id"] == str(invoice["journal_entry_id"])
  # The tracked send's copy is cleaned up with the failed delivery; the underlag is archived on the verifikat.
  assert [(d["journal_entry_id"], d["upload_source"]) for d in await documents(session, company)] == [(invoice["journal_entry_id"], "system")]


async def test_with_nothing_booked_a_failed_email_puts_the_draft_back(
  client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, email_service: FakeEmailService, journal: list[Any], emitted: list[str]
) -> None:
  await seed(session, company, user, settings={"accounting_method": "cash"})
  email_service.result = SendEmailResult(success=False, error="SMTP error", provider="resend")
  res = await client.post(URL)
  assert res.status_code == 502
  assert code(res) == "INVOICE_SEND_PROVIDER_FAILED"
  assert res.json()["error"]["details"]["retryable"] is True
  assert (await row(session))["status"] == "draft"
  assert journal == []
  assert await documents(session, company) == []
  assert "invoice.sent" not in emitted


async def test_does_not_call_the_provider_when_the_delivery_history_cannot_be_saved(
  client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, email_service: FakeEmailService, monkeypatch: pytest.MonkeyPatch
) -> None:
  await seed(session, company, user)
  monkeypatch.setattr(send_endpoints, "send_tracked_invoice_email", failing(RuntimeError("snapshot insert failed")))
  res = await client.post(URL)
  assert res.status_code == 502
  assert code(res) == "INVOICE_SEND_ISSUED_NOT_DELIVERED"
  assert email_service.sent == []


async def test_keeps_the_retryable_provider_failure_for_a_credit_note(
  client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, email_service: FakeEmailService
) -> None:
  await seed_credit(session, company, user)
  email_service.result = SendEmailResult(success=False, error="SMTP error", provider="resend")
  res = await client.post(CREDIT_URL)
  assert res.status_code == 502
  assert code(res) == "INVOICE_SEND_PROVIDER_FAILED"
  assert res.json()["error"]["details"]["retryable"] is True


async def test_does_not_allocate_an_invoice_number_when_the_delivery_reservation_fails(
  client: httpx.AsyncClient,
  session: AsyncSession,
  company: UUID,
  user: User,
  email_service: FakeEmailService,
  numbers: list[Any],
  monkeypatch: pytest.MonkeyPatch,
) -> None:
  await seed(session, company, user, invoice_number=None)
  tracked: list[Any] = []

  async def track(*args: Any, **kwargs: Any) -> Any:
    tracked.append(kwargs)

  monkeypatch.setattr(send_endpoints, "reserve_invoice_delivery", failing(RuntimeError("reservation failed")))
  monkeypatch.setattr(send_endpoints, "send_tracked_invoice_email", track)
  res = await client.post(URL)
  assert res.status_code == 500
  assert code(res) == "INVOICE_SEND_SNAPSHOT_FAILED"
  assert res.json()["error"]["details"]["retryable"] is False
  assert numbers == []
  assert tracked == []
  assert email_service.sent == []


async def test_returns_400_on_malformed_lines_before_any_email_is_sent(
  client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, email_service: FakeEmailService
) -> None:
  await seed(session, company, user)
  res = await client.post(URL, json={"lines": [{"account_number": "bad", "debit_amount": -1}]})
  assert res.status_code == 400
  assert email_service.sent == []


async def test_returns_400_on_unbalanced_lines_before_any_email_is_sent(
  client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, email_service: FakeEmailService
) -> None:
  await seed(session, company, user)
  lines = [{"account_number": "1510", "debit_amount": 100, "credit_amount": 0}, {"account_number": "3001", "debit_amount": 0, "credit_amount": 90}]
  res = await client.post(URL, json={"lines": lines})
  assert res.status_code == 400
  assert code(res) == "INVOICE_MARK_SENT_LINES_UNBALANCED"
  assert email_service.sent == []


async def test_books_user_edited_lines_verbatim_and_skips_accrual_schedules(
  client: httpx.AsyncClient,
  session: AsyncSession,
  company: UUID,
  user: User,
  email_service: FakeEmailService,
  journal: list[Any],
  monkeypatch: pytest.MonkeyPatch,
) -> None:
  await seed(session, company, user)
  schedules: list[Any] = []

  async def create_schedules(*args: Any) -> Any:
    schedules.append(args)

  monkeypatch.setattr(issue_and_book, "create_schedules_for_customer_invoice", create_schedules)
  lines = [
    {"account_number": "1510", "debit_amount": 12500, "credit_amount": 0},
    {"account_number": "3001", "debit_amount": 0, "credit_amount": 10000},
    {"account_number": "2611", "debit_amount": 0, "credit_amount": 2500},
  ]
  res = await client.post(URL, json={"lines": lines})
  assert res.status_code == 200
  assert res.json()["success"] is True
  assert len(email_service.sent) == 1
  assert schedules == []
  [args] = journal
  custom = args[5]["customLines"]
  assert [(line["account_number"], line["debit_amount"], line["credit_amount"]) for line in custom] == [
    ("1510", 12500, 0),
    ("3001", 0, 10000),
    ("2611", 0, 2500),
  ]
  entry_lines = await session.execute(
    text("SELECT account_number, debit_amount, credit_amount FROM journal_entry_lines WHERE journal_entry_id = :j ORDER BY debit_amount DESC, account_number"),
    {"j": (await row(session))["journal_entry_id"]},
  )
  assert [(r[0], int(r[1]), int(r[2])) for r in entry_lines.all()] == [("1510", 12500, 0), ("2611", 0, 2500), ("3001", 0, 10000)]


async def test_returns_400_for_an_email_subject_over_200_characters_before_anything_is_issued(
  client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, email_service: FakeEmailService, journal: list[Any]
) -> None:
  await seed(session, company, user)
  res = await client.post(URL, json={"email_subject": "x" * 201})
  assert res.status_code == 400
  assert journal == []
  assert email_service.sent == []
  assert (await row(session))["status"] == "draft"


async def test_returns_400_for_an_email_message_over_5000_characters(
  client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, email_service: FakeEmailService
) -> None:
  await seed(session, company, user)
  res = await client.post(URL, json={"email_body": "x" * 5001})
  assert res.status_code == 400
  assert email_service.sent == []


async def test_writes_the_email_with_this_sends_own_subject_and_message_without_storing_them(
  client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, email_service: FakeEmailService
) -> None:
  await seed(session, company, user)
  res = await client.post(URL, json={"email_subject": "Faktura {fakturanummer} för juli", "email_body": "Hej! Här kommer julifakturan."})
  assert res.status_code == 200
  [sent] = email_service.sent
  assert sent.subject == "Faktura F-2024001 för juli"
  assert "Hej! Här kommer julifakturan." in sent.text
  assert "Hej! Här kommer julifakturan." in sent.html
  # Never written to the invoice row.
  invoice = await row(session)
  assert "email_subject" not in invoice
  assert "email_body" not in invoice


async def test_renders_the_final_pdf_as_if_already_sent(
  client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, email_service: FakeEmailService, render_spy: RenderSpy
) -> None:
  await seed(session, company, user)
  res = await client.post(URL)
  assert res.status_code == 200
  # The fixture is numbered, so the preflight is skipped and the template renders once, as 'sent' (no UTKAST stamp).
  assert len(render_spy.calls) == 1
  assert render_spy.last.invoice["status"] == "sent"
  assert render_spy.last.invoice["invoice_number"] == "F-2024001"


async def test_refuses_a_delivery_note_before_anything_is_issued(
  client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, email_service: FakeEmailService
) -> None:
  """It is marked sent, never emailed."""
  await seed(session, company, user, document_type="delivery_note")
  res = await client.post(URL)
  assert res.status_code == 400
  assert code(res) == "INVOICE_SEND_DELIVERY_NOTE"
  assert await deliveries(session) == []
  assert email_service.sent == []


async def test_refuses_a_credit_note_imported_without_a_link_before_a_number_is_taken(
  client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, email_service: FakeEmailService, numbers: list[Any]
) -> None:
  await seed(session, company, user, invoice_number=None, total=-500)
  res = await client.post(URL)
  assert res.status_code == 400
  assert code(res) == "INVOICE_CREDIT_NOTE_NOT_ISSUABLE"
  assert "details" not in res.json()["error"]
  assert numbers == []
  assert await deliveries(session) == []
  assert email_service.sent == []


async def test_refuses_a_deferred_credit_with_the_original_booking_code_and_emails_nothing(
  client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, email_service: FakeEmailService
) -> None:
  """accounted#45: the unbooked original has no räkenskapsår of its own, so it cannot be booked before the credit."""
  await seed_credit(session, company, user, period=False)
  await insert_fiscal_period(session, user.id, company, period_start=date(2025, 1, 1), period_end=date(2025, 12, 31), name="2025")
  await session.execute(text("UPDATE invoices SET invoice_date = '2025-02-01' WHERE id = :i"), {"i": CREDIT_ID})
  await upsert_settings(session, company, user.id, defer_invoice_booking=True)
  res = await client.post(CREDIT_URL)
  assert res.status_code == 400
  assert code(res) == "INVOICE_CREDIT_ORIGINAL_BOOK_FAILED"
  assert res.json()["error"]["details"]["original_booking_code"] == "INVOICE_BOOK_NO_FISCAL_PERIOD"
  assert (await row(session, CREDIT_ID))["status"] == "draft"
  assert await posted_entries(session, company) == []
  assert email_service.sent == []


async def test_sends_a_quote_as_a_quote(client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, email_service: FakeEmailService) -> None:
  """crm#1202: it never books, its decision (quote_status) is left alone, and the reply names it."""
  await seed(session, company, user, document_type="quote", invoice_number="OF-001", quote_status="open", valid_until=date(2024, 7, 15))
  res = await client.post(URL)
  assert res.status_code == 200
  assert res.json()["message"] == "Offerten har skickats till kund@test.se"
  assert len(email_service.sent) == 1
  assert await posted_entries(session, company) == []
  quote = await row(session)
  assert (quote["status"], quote["quote_status"]) == ("sent", "open")


async def attach(session: AsyncSession, company: UUID, user: User, name: str, content: bytes) -> UUID:
  document = await document_service.upload_document(
    session, user.id, company, {"name": name, "buffer": content, "type": "application/pdf"}, {"upload_source": "file_upload"}
  )
  await session.execute(
    text("INSERT INTO invoice_attachments (company_id, invoice_id, document_id, created_at) VALUES (:c, :i, CAST(:d AS uuid), clock_timestamp())"),
    {"c": company, "i": INVOICE_ID, "d": str(document["id"])},
  )
  return UUID(str(document["id"]))


async def test_emails_the_invoices_own_attachments_with_the_delivery(
  client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, email_service: FakeEmailService
) -> None:
  """crm#1269: after the invoice's own PDF, in the order they were added."""
  await seed(session, company, user)
  await attach(session, company, user, "tidrapport-juli.pdf", b"%PDF-1.7 time report")
  await attach(session, company, user, "avtal.pdf", b"%PDF-1.7 contract")
  res = await client.post(URL)
  assert res.status_code == 200
  [sent] = email_service.sent
  assert [(a.filename, a.content, a.content_type) for a in sent.attachments[1:]] == [
    ("tidrapport-juli.pdf", b"%PDF-1.7 time report", "application/pdf"),
    ("avtal.pdf", b"%PDF-1.7 contract", "application/pdf"),
  ]
  assert sent.attachments[0].filename.startswith("Test Firma x Test AB Faktura nr F-2024001")


async def test_refuses_attachments_over_the_size_limit_before_a_number_is_allocated_or_anything_issued(
  client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, email_service: FakeEmailService, numbers: list[Any]
) -> None:
  await seed(session, company, user, invoice_number=None)
  document = await attach(session, company, user, "ritning.pdf", b"%PDF-1.7 drawing")
  await session.execute(text("UPDATE document_attachments SET file_size_bytes = 26214401 WHERE id = :d"), {"d": document})
  res = await client.post(URL)
  assert res.status_code == 400
  assert code(res) == "INVOICE_ATTACHMENTS_TOO_LARGE"
  assert "25 MB" in res.json()["error"]["message"]
  assert await deliveries(session) == []
  assert numbers == []
  assert await posted_entries(session, company) == []
  assert email_service.sent == []
