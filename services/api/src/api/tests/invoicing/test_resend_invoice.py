"""Ports of src/lib/invoices/__tests__/resend-eligibility.test.ts (5), resend-invoice.test.ts (11) and
src/app/api/invoices/[id]/resend/__tests__/route.test.ts (9). The send runs for real up to the mocked email service: the
delivery row it records is the TS's recorded sendTrackedInvoiceEmail call."""

from typing import Any
from uuid import UUID, uuid4

import httpx
import pytest
import pytest_asyncio
import structlog
from api.invoices import resend_invoice
from api.invoices.resend_eligibility import is_invoice_resend_eligible
from api.invoices.resend_invoice import ResendInvoiceResult, ResendRefusal, resend_invoice_email
from api.mailer.service import SendEmailResult
from api.models.user import User
from api.onboarding import service as onboarding_service
from api.parties.rpc import RpcError
from api.tests.fixtures.pg import as_user
from api.tests.invoicing.conftest import FakeEmailService, insert_customer, insert_invoice, invoice_row, upsert_settings
from api.tests.invoicing.invoice_file_rows import Archive, archive, insert_delivery, insert_file, link
from api.tests.ledger.conftest import anonymous
from fastapi import FastAPI
from fastapi.responses import JSONResponse
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

__all__ = ["archive"]


class TestIsInvoiceResendEligible:
  @pytest.mark.parametrize("status", ["sent", "overdue"])
  def test_accepts_an_unpaid_faktura(self, status: str) -> None:
    assert is_invoice_resend_eligible({"document_type": "invoice", "status": status}) is True

  @pytest.mark.parametrize("status", ["draft", "paid", "partially_paid", "credited", "cancelled"])
  def test_refuses_status(self, status: str) -> None:
    assert is_invoice_resend_eligible({"document_type": "invoice", "status": status}) is False

  def test_accepts_a_sent_kreditfaktura(self) -> None:
    assert is_invoice_resend_eligible({"document_type": "invoice", "status": "sent", "credited_invoice_id": "orig"}) is True

  @pytest.mark.parametrize("document_type", ["quote", "proforma", "delivery_note"])
  def test_refuses_document_type(self, document_type: str) -> None:
    assert is_invoice_resend_eligible({"document_type": document_type, "status": "sent"}) is False

  def test_treats_a_missing_document_type_as_a_regular_invoice(self) -> None:
    assert is_invoice_resend_eligible({"status": "sent", "document_type": None}) is True


class World:
  def __init__(self, session: AsyncSession, company: UUID, user: User, archive: Archive, email: FakeEmailService, invoice: UUID, document: UUID) -> None:
    self.session, self.company, self.user, self.archive, self.email = session, company, user, archive, email
    self.invoice, self.document = invoice, document

  async def run(self) -> ResendInvoiceResult | ResendRefusal:
    async with as_user(self.session, self.user.id, self.company):
      return await resend_invoice_email(
        self.session,
        email_service=self.email,  # type: ignore[arg-type]
        company_id=self.company,
        user_id=self.user.id,
        user_email="owner@test.se",
        invoice_id=str(self.invoice),
        log=structlog.get_logger("test"),
      )

  async def deliveries(self) -> list[dict[str, Any]]:
    rows = await self.session.execute(text("SELECT * FROM invoice_deliveries WHERE invoice_id = :i ORDER BY created_at"), {"i": self.invoice})
    return [dict(r) for r in rows.mappings()]


@pytest_asyncio.fixture
async def world(session: AsyncSession, company: UUID, user: User, archive: Archive, email_service: FakeEmailService) -> World:
  await upsert_settings(session, company, user.id, company_name="Acme AB", email="faktura@acme.se")
  customer = await insert_customer(session, company, user.id, "Kund AB", email="kund@test.se", language="sv")
  invoice = await insert_invoice(session, company, user.id, status="sent", invoice_number="2026-0042", customer_id=customer)
  document = await insert_file(session, company, user.id, "Faktura-2026-0042.pdf", archive=archive, content=b"the-sent-pdf")
  await insert_delivery(session, company, user.id, invoice, document)
  return World(session, company, user, archive, email_service, invoice, document)


@pytest.mark.asyncio
class TestResendInvoiceEmail:
  async def test_emails_the_archived_file_as_a_copy_and_records_it_against_the_same_document(self, world: World) -> None:
    result = await world.run()

    assert isinstance(result, ResendInvoiceResult)
    [sent] = world.email.sent
    assert sent.to == ["kund@test.se"]
    assert sent.subject == "Kopia: Faktura 2026-0042 från Acme AB"
    assert [(a.filename, a.content) for a in sent.attachments] == [("Faktura-2026-0042.pdf", b"the-sent-pdf")]
    assert "Det här är en kopia av faktura 2026-0042 som skickades 2026-10-01." in sent.text
    assert (result.message_id, result.recipient_counts, result.tracking_warning) == ("msg-1", {"to": 1, "cc": 0}, None)
    [new] = [d for d in await world.deliveries() if str(d["id"]) == result.delivery_id]
    assert (new["status"], new["document_attachment_id"], new["attachment_filename"]) == ("sent", world.document, "Faktura-2026-0042.pdf")
    assert world.archive.reads == [f"documents/{world.company}/{world.document}"]

  async def test_changes_nothing_on_the_invoice_itself(self, world: World) -> None:
    before = await invoice_row(world.session, world.invoice)
    assert isinstance(await world.run(), ResendInvoiceResult)
    assert await invoice_row(world.session, world.invoice) == before

  async def test_carries_the_files_the_invoice_was_emailed_with(self, world: World) -> None:
    report = await insert_file(world.session, world.company, world.user.id, "tidrapport.pdf", archive=world.archive, content=b"report")
    await world.session.execute(text("ALTER TABLE invoice_attachments DISABLE TRIGGER USER"))
    await link(world.session, "invoice_attachments", world.company, world.invoice, report)
    await world.session.execute(text("ALTER TABLE invoice_attachments ENABLE TRIGGER USER"))

    assert isinstance(await world.run(), ResendInvoiceResult)

    assert [(a.filename, a.content) for a in world.email.sent[0].attachments[1:]] == [("tidrapport.pdf", b"report")]

  async def test_refuses_an_invoice_that_does_not_exist_in_the_company(self, world: World) -> None:
    world.invoice = uuid4()
    assert await world.run() == ResendRefusal("INVOICE_NOT_FOUND")
    assert world.email.sent == []

  @pytest.mark.parametrize("status", ["paid", "partially_paid", "credited", "draft"])
  async def test_refuses_a_not_resendable_invoice(self, world: World, status: str) -> None:
    world.invoice = await insert_invoice(world.session, world.company, world.user.id, status=status, invoice_number="2026-0099")
    assert await world.run() == ResendRefusal("INVOICE_RESEND_NOT_ELIGIBLE", {"currentStatus": status})
    assert await world.deliveries() == []

  async def test_refuses_when_the_customer_has_no_email_address(self, world: World) -> None:
    await world.session.execute(text("UPDATE customers SET email = NULL WHERE company_id = :c"), {"c": world.company})
    result = await world.run()
    assert isinstance(result, ResendRefusal)
    assert result.code == "INVOICE_SEND_NO_CUSTOMER_EMAIL"

  async def test_refuses_an_invoice_that_was_marked_sent_by_hand_never_emailed_from_here(self, world: World) -> None:
    customer = (await invoice_row(world.session, world.invoice))["customer_id"]
    world.invoice = await insert_invoice(world.session, world.company, world.user.id, status="sent", invoice_number="2026-0043", customer_id=customer)
    await insert_delivery(world.session, world.company, world.user.id, world.invoice, status="marked_sent")
    assert await world.run() == ResendRefusal("INVOICE_RESEND_NO_ARCHIVED_COPY")
    assert world.archive.reads == []

  async def test_refuses_when_the_delivery_history_cannot_be_read(self, world: World, monkeypatch: pytest.MonkeyPatch) -> None:
    from api.invoices import delivery_summaries

    async def fail(*_args: Any) -> Any:
      raise RpcError("rpc failed", "XX000")

    monkeypatch.setattr(delivery_summaries, "list_invoice_delivery_summaries", fail)
    assert await world.run() == ResendRefusal("INVOICE_RESEND_ARCHIVE_UNAVAILABLE")

  async def test_never_sends_a_file_that_does_not_match_the_archived_checksum(self, world: World) -> None:
    world.archive.files = dict.fromkeys(world.archive.files, b"some other file")
    assert await world.run() == ResendRefusal("INVOICE_RESEND_ARCHIVE_UNAVAILABLE")
    assert world.email.sent == []
    assert len(await world.deliveries()) == 1

  async def test_refuses_when_the_archived_file_cannot_be_downloaded(self, world: World) -> None:
    world.archive.files = {}
    assert await world.run() == ResendRefusal("INVOICE_RESEND_ARCHIVE_UNAVAILABLE")
    assert world.email.sent == []

  async def test_reports_a_provider_failure_as_retryable(self, world: World) -> None:
    world.email.result = SendEmailResult(success=False, error="rejected", provider="resend")
    assert await world.run() == ResendRefusal("INVOICE_SEND_PROVIDER_FAILED", {"retryable": True})


@pytest.mark.asyncio
class TestResendRoute:
  async def test_returns_401_when_not_authenticated(self, app: FastAPI, world: World) -> None:
    assert (await anonymous(app, "POST", f"/invoices/{world.invoice}/resend")).status_code == 401
    assert world.email.sent == []

  async def test_returns_503_when_the_email_service_is_not_configured(self, client: httpx.AsyncClient, world: World) -> None:
    world.email.configured = False
    assert (await client.post(f"/invoices/{world.invoice}/resend")).status_code == 503
    assert world.email.sent == []

  async def test_returns_the_sandbox_refusal_before_anything_is_read(self, client: httpx.AsyncClient, world: World, monkeypatch: pytest.MonkeyPatch) -> None:
    async def blocked(*_args: Any) -> JSONResponse:
      return JSONResponse({"error": {"code": "SANDBOX"}}, status_code=403)

    async def unreached(*_args: Any, **_kwargs: Any) -> Any:
      raise AssertionError("read past the sandbox guard")

    monkeypatch.setattr(onboarding_service, "guard_sandbox", blocked)
    monkeypatch.setattr(resend_invoice, "resend_invoice_email", unreached)
    assert (await client.post(f"/invoices/{world.invoice}/resend")).status_code == 403

  async def test_returns_404_when_the_invoice_does_not_exist(self, client: httpx.AsyncClient, world: World) -> None:
    for missing in ("missing", str(uuid4())):
      res = await client.post(f"/invoices/{missing}/resend")
      assert (res.status_code, res.json()["error"]["code"]) == (404, "INVOICE_NOT_FOUND")

  async def test_returns_409_for_a_paid_invoice(self, client: httpx.AsyncClient, world: World) -> None:
    paid = await insert_invoice(world.session, world.company, world.user.id, status="paid", invoice_number="2026-0050")
    res = await client.post(f"/invoices/{paid}/resend")
    assert (res.status_code, res.json()["error"]["code"]) == (409, "INVOICE_RESEND_NOT_ELIGIBLE")
    assert res.json()["error"]["details"] == {"currentStatus": "paid"}
    assert world.email.sent == []

  async def test_returns_400_when_the_customer_has_no_email_address(self, client: httpx.AsyncClient, world: World) -> None:
    await world.session.execute(text("UPDATE customers SET email = NULL WHERE company_id = :c"), {"c": world.company})
    res = await client.post(f"/invoices/{world.invoice}/resend")
    assert (res.status_code, res.json()["error"]["code"]) == (400, "INVOICE_SEND_NO_CUSTOMER_EMAIL")

  async def test_returns_409_when_nothing_was_emailed_from_here(self, client: httpx.AsyncClient, world: World) -> None:
    customer = (await invoice_row(world.session, world.invoice))["customer_id"]
    invoice = await insert_invoice(world.session, world.company, world.user.id, status="sent", invoice_number="2026-0051", customer_id=customer)
    res = await client.post(f"/invoices/{invoice}/resend")
    assert (res.status_code, res.json()["error"]["code"]) == (409, "INVOICE_RESEND_NO_ARCHIVED_COPY")
    assert "Ladda ner PDF:en" in res.json()["error"]["message"]

  async def test_emails_the_copy_and_returns_the_new_delivery(self, client: httpx.AsyncClient, world: World) -> None:
    res = await client.post(f"/invoices/{world.invoice}/resend")
    assert res.status_code == 200
    assert res.headers["cache-control"] == "private, no-store"
    [_, new] = await world.deliveries()
    assert res.json() == {"data": {"delivery_id": str(new["id"]), "recipient_counts": {"to": 1, "cc": 0}}}
    assert world.email.sent[0].subject == "Kopia: Faktura 2026-0042 från Acme AB"
    assert new["document_attachment_id"] == world.document

  async def test_returns_502_when_the_provider_refuses_the_email(self, client: httpx.AsyncClient, world: World) -> None:
    world.email.result = SendEmailResult(success=False, error="rejected", provider="resend")
    res = await client.post(f"/invoices/{world.invoice}/resend")
    assert (res.status_code, res.json()["error"]["code"]) == (502, "INVOICE_SEND_PROVIDER_FAILED")
