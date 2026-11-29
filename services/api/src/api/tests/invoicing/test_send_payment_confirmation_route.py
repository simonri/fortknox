"""Port of src/app/api/invoices/[id]/send-payment-confirmation/__tests__/route.test.ts (12 cases, the it.each
counted once): POST /invoices/{id}/send-payment-confirmation.

The TS mocked the email service, the invoice sender, the sandbox guard, the capability check and react-pdf. Here the
rows are real, the email service is `email_service` (registered as Accounted's getEmailService was mocked), the
sender lookup answers None as resolveInvoiceSender's mock did, and the template is `render_spy`; the QR resolver and
everything else before the template run for real (the paid re-render's missing pay-again QR is proven, not mocked).
"""

from datetime import UTC, date, datetime
from typing import Any
from uuid import UUID

import httpx
import pytest
from api.invoices import pdf_endpoints
from api.models.user import User
from api.tests.invoicing.conftest import FakeEmailService, RenderSpy, insert_customer, insert_invoice, upsert_settings
from api.tests.ledger.conftest import anonymous
from fastapi import FastAPI
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio

INVOICE_ID = UUID("31111111-1111-4111-8111-111111111111")
URL = f"/invoices/{INVOICE_ID}/send-payment-confirmation"


@pytest.fixture(autouse=True)
def _no_sender(monkeypatch: pytest.MonkeyPatch) -> None:
  async def resolve(session: Any, company_id: Any, company_name: Any) -> None:
    return None

  monkeypatch.setattr(pdf_endpoints, "resolve_invoice_sender", resolve)


async def seed(
  session: AsyncSession, company: UUID, user: User, *, settings: dict[str, Any] | None = None, customer: dict[str, Any] | None = None, **invoice: Any
) -> None:
  """makeCompanySettings({company_name: 'Acme AB', email: 'faktura@acme.se', bankgiro: '123-4567'}), makeCustomer({name:
  'Kund AB', email: 'kund@test.se', language: 'sv'}) and the paid makeInvoice with its one Consulting row."""
  await upsert_settings(
    session,
    company,
    user.id,
    **{
      "company_name": "Acme AB",
      "email": "faktura@acme.se",
      "bankgiro": "123-4567",
      "vat_registered": True,
      "vat_number": "SE556012579001",
      **(settings or {}),
    },
  )
  customer_id = await insert_customer(
    session, company, user.id, "Kund AB", **{"email": "kund@test.se", "language": "sv", "customer_type": "swedish_business", **(customer or {})}
  )
  await insert_invoice(
    session,
    company,
    user.id,
    id=INVOICE_ID,
    customer_id=customer_id,
    **{
      "invoice_number": "2026-0042",
      "status": "paid",
      "paid_amount": 12500,
      "remaining_amount": 0,
      "paid_at": datetime(2026, 8, 17, 12, tzinfo=UTC),
      "invoice_date": date(2026, 6, 15),
      **invoice,
    },
  )
  await session.execute(
    text("""
      INSERT INTO invoice_items (invoice_id, sort_order, description, quantity, unit, unit_price, line_total, vat_rate, vat_amount)
      VALUES (:i, 0, 'Consulting', 10, 'tim', 1000, 10000, 25, 2500)
    """),
    {"i": INVOICE_ID},
  )


async def test_returns_401_when_not_authenticated(app: FastAPI, company: UUID, email_service: FakeEmailService) -> None:
  assert (await anonymous(app, "POST", URL)).status_code == 401
  assert email_service.sent == []


async def test_returns_503_when_the_email_service_is_not_configured(client: httpx.AsyncClient, company: UUID, email_service: FakeEmailService) -> None:
  email_service.configured = False
  assert (await client.post(URL)).status_code == 503


async def test_returns_404_when_the_invoice_does_not_exist(client: httpx.AsyncClient, company: UUID, email_service: FakeEmailService) -> None:
  res = await client.post("/invoices/missing/send-payment-confirmation")
  assert res.status_code == 404
  assert res.json()["error"]["code"] == "INVOICE_PAID_NOT_FOUND"


@pytest.mark.parametrize("status", ["sent", "partially_paid", "overdue", "draft"])
async def test_returns_409_without_rendering_or_mailing_when_the_invoice_is_not_paid(
  client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, email_service: FakeEmailService, render_spy: RenderSpy, status: str
) -> None:
  await seed(session, company, user, status=status, paid_amount=None, remaining_amount=None, paid_at=None)
  res = await client.post(URL)
  assert res.status_code == 409
  assert res.json()["error"]["code"] == "INVOICE_PAYMENT_CONFIRMATION_NOT_PAID"
  assert render_spy.calls == []
  assert email_service.sent == []


async def test_returns_400_when_the_customer_has_no_email(
  client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, email_service: FakeEmailService
) -> None:
  await seed(session, company, user, customer={"email": None})
  res = await client.post(URL)
  assert res.status_code == 400
  assert res.json()["error"]["code"] == "INVOICE_SEND_NO_CUSTOMER_EMAIL"
  assert email_service.sent == []


async def test_returns_404_when_company_settings_are_missing(
  client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, email_service: FakeEmailService
) -> None:
  await seed(session, company, user)
  await session.execute(text("DELETE FROM company_settings WHERE company_id = :c"), {"c": company})
  res = await client.post(URL)
  assert res.status_code == 404
  assert res.json()["error"]["code"] == "INVOICE_SEND_COMPANY_SETTINGS_MISSING"


async def test_uses_the_configured_reply_address_over_the_company_email(
  client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, email_service: FakeEmailService, render_spy: RenderSpy
) -> None:
  await seed(session, company, user, settings={"invoice_email_reply_to": "svar@acme.se"})
  assert (await client.post(URL)).status_code == 200
  assert email_service.sent[0].reply_to == "svar@acme.se"


async def test_falls_back_to_the_sender_for_reply_to_and_never_copies_the_login_email(
  client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, email_service: FakeEmailService, render_spy: RenderSpy
) -> None:
  await seed(session, company, user, settings={"email": None, "invoice_email_cc_addresses": None, "invoice_email_bcc_addresses": None})
  assert (await client.post(URL)).status_code == 200
  sent = email_service.sent[0]
  assert sent.reply_to == user.email
  assert sent.cc == []
  assert sent.bcc == []
  assert "Svara direkt på detta mejl" in sent.html


async def test_emails_the_paid_re_render_as_a_betalningsbekraftelse_without_touching_the_invoice(
  client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, email_service: FakeEmailService, render_spy: RenderSpy
) -> None:
  await seed(session, company, user)
  before = dict(
    (await session.execute(text("SELECT status, updated_at, paid_amount, remaining_amount FROM invoices WHERE id = :i"), {"i": INVOICE_ID})).mappings().one()
  )
  render_spy.buffer = b"fake-paid-pdf"
  res = await client.post(URL)
  body = res.json()
  assert res.status_code == 200
  assert body["success"] is True
  assert "kund@test.se" in body["message"]
  assert body["messageId"] == "msg-1"
  # The row is rendered as stored (status paid): the template stamps BETALD.
  assert render_spy.last.invoice["status"] == "paid"
  assert len(email_service.sent) == 1
  sent = email_service.sent[0]
  assert sent.to == ["kund@test.se"]
  assert sent.subject == "Betalningsbekräftelse för faktura 2026-0042 från Acme AB"
  assert "betald i sin helhet" in sent.html
  assert "Betalt belopp:" in sent.text
  assert sent.reply_to == "faktura@acme.se"
  assert sent.from_name == "Acme AB"
  assert [(a.filename, a.content, a.content_type) for a in sent.attachments] == [("Betalningsbekraftelse-2026-0042.pdf", b"fake-paid-pdf", "application/pdf")]
  # No status flip, no delivery-history row, no journal write: the confirmation is a resend, not an issuance.
  after = dict(
    (await session.execute(text("SELECT status, updated_at, paid_amount, remaining_amount FROM invoices WHERE id = :i"), {"i": INVOICE_ID})).mappings().one()
  )
  assert after == before
  assert (await session.execute(text("SELECT count(*) FROM invoice_deliveries WHERE invoice_id = :i"), {"i": INVOICE_ID})).scalar_one() == 0
  assert (await session.execute(text("SELECT count(*) FROM journal_entries WHERE company_id = :c"), {"c": company})).scalar_one() == 0


async def test_attaches_no_pay_again_qr_neither_swish_nor_the_payment_link(
  client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, email_service: FakeEmailService, render_spy: RenderSpy
) -> None:
  await seed(session, company, user, settings={"swish": "1234567890", "invoice_show_swish": True}, payment_link_url="https://pay.example.test/inv-1")
  assert (await client.post(URL)).status_code == 200
  assert len(render_spy.calls) == 1
  assert render_spy.last.invoice["status"] == "paid"
  # The one QR slot stays empty: a paid invoice asks for no payment.
  assert render_spy.last.payment_qr is None


async def test_returns_502_when_the_provider_refuses_the_email(
  client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, email_service: FakeEmailService, render_spy: RenderSpy
) -> None:
  from api.mailer.service import SendEmailResult

  await seed(session, company, user)
  email_service.result = SendEmailResult(success=False, error="provider down")
  res = await client.post(URL)
  assert res.status_code == 502
  assert res.json()["error"]["code"] == "INVOICE_SEND_PROVIDER_FAILED"


async def test_returns_500_when_the_pdf_cannot_be_rendered_and_sends_nothing(
  client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, email_service: FakeEmailService, render_spy: RenderSpy
) -> None:
  await seed(session, company, user)
  render_spy.fail = RuntimeError("render failed")
  res = await client.post(URL)
  assert res.status_code == 500
  assert res.json()["error"]["code"] == "INVOICE_PDF_RENDER_FAILED"
  assert email_service.sent == []
