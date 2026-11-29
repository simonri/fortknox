"""Port of src/lib/invoices/__tests__/invoice-deliveries.test.ts (11 cases): the tracked invoice email
(api.invoices.invoice_deliveries) and the manual delivery record (api.invoices.issue_and_book).

The TS mocked the service client's RPCs. Here the ported RPCs run against a real reserved delivery row, so a case
reads the row they leave. The document service and the brand sender stay faked, as the TS mocked them; the fake
upload writes a real document_attachments row (the capture's foreign key). A queued RPC `{ error }` or an unexpected
returned id replaces the RPC's port for that case.
"""

from datetime import UTC, datetime
from typing import Any
from uuid import UUID, uuid4

import pytest
from api.invoices import invoice_deliveries
from api.invoices.invoice_deliveries import reserve_invoice_delivery, send_tracked_invoice_email
from api.invoices.issue_and_book import InvoiceDeliverySnapshotError, record_manual_invoice_delivery
from api.mailer.brand_sender import BrandSender
from api.mailer.service import SendEmailOptions, SendEmailResult
from api.models.user import User
from api.tests.invoicing.conftest import insert_document, insert_invoice
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio


class FakeEmailService:
  def __init__(self, result: SendEmailResult) -> None:
    self.result = result
    self.calls: list[SendEmailOptions] = []

  def is_configured(self) -> bool:
    return True

  async def send_email(self, options: SendEmailOptions) -> SendEmailResult:
    self.calls.append(options)
    return self.result


class World:
  def __init__(self, session: AsyncSession, company: UUID, user: User, monkeypatch: pytest.MonkeyPatch) -> None:
    self.session, self.company, self.user, self.monkeypatch = session, company, user, monkeypatch
    self.uploaded: list[str] = []
    self.deleted: list[tuple[Any, str]] = []
    self.sender = BrandSender(from_name=None, from_address=None, reply_to=None, brand=None)
    self.sender_calls: list[Any] = []

    async def upload_document(_session: AsyncSession, user_id: Any, company_id: Any, file: dict[str, Any], options: dict[str, Any]) -> dict[str, Any]:
      document_id = str(await insert_document(session, company, user.id, file_name=file["name"]))
      self.uploaded.append(document_id)
      return {"id": document_id, "sha256_hash": "sha256-exact-pdf"}

    async def delete_document(_session: AsyncSession, company_id: Any, document_id: str) -> dict[str, Any]:
      self.deleted.append((company_id, document_id))
      return {"ok": True}

    async def get_sender_for_company(company_id: Any) -> BrandSender:
      self.sender_calls.append(company_id)
      return self.sender

    monkeypatch.setattr(invoice_deliveries.document_service, "upload_document", upload_document)
    monkeypatch.setattr(invoice_deliveries.document_service, "delete_document", delete_document)
    monkeypatch.setattr(invoice_deliveries, "get_sender_for_company", get_sender_for_company)

  async def reserved(self) -> tuple[str, str]:
    invoice_id = str(await insert_invoice(self.session, self.company, self.user.id, status="draft", invoice_number="F-1001"))
    delivery_id = await reserve_invoice_delivery(self.session, company_id=self.company, user_id=self.user.id, invoice_id=invoice_id)
    return invoice_id, delivery_id

  async def send(self, email: FakeEmailService) -> Any:
    invoice_id, delivery_id = await self.reserved()
    self.invoice_id, self.delivery_id = invoice_id, delivery_id
    return await send_tracked_invoice_email(
      self.session,
      email_service=email,
      company_id=self.company,
      user_id=self.user.id,
      invoice_id=invoice_id,
      delivery_id=delivery_id,
      to="customer@example.com",
      cc=["accounting@example.com"],
      bcc=["archive@example.com"],
      reply_to="sender@example.com",
      from_name="Example AB",
      subject="Faktura F-1001",
      html="<p>Hej!</p>",
      text_body="Hej!",
      filename="faktura-f-1001.pdf",
      pdf_buffer=b"exact-pdf",
    )

  async def delivery(self) -> dict[str, Any]:
    row = (await self.session.execute(text("SELECT * FROM invoice_deliveries WHERE id = :id"), {"id": self.delivery_id})).mappings().one()
    return dict(row)

  def replace_finalize(self, *, raises: bool = False, returns: str | None = None) -> None:
    async def finalize(_session: AsyncSession, **_kwargs: Any) -> str:
      if raises:
        raise invoice_deliveries._RpcRefusal("update failed")
      assert returns is not None
      return returns

    self.monkeypatch.setattr(invoice_deliveries, "_finalize_rpc", finalize)


@pytest.fixture
def world(session: AsyncSession, company: UUID, user: User, monkeypatch: pytest.MonkeyPatch) -> World:
  return World(session, company, user, monkeypatch)


class TestInvoiceDeliveryTracking:
  async def test_persists_the_exact_payload_before_sending_and_records_provider_success(self, world: World) -> None:
    email = FakeEmailService(SendEmailResult(success=True, provider="resend", message_id="provider-message-1"))
    result = await world.send(email)

    row = await world.delivery()
    assert (row["to_addresses"], row["cc_addresses"], row["bcc_addresses"]) == (["customer@example.com"], ["accounting@example.com"], ["archive@example.com"])
    assert (row["subject"], row["body_text"], row["body_html"]) == ("Faktura F-1001", "Hej!", "<p>Hej!</p>")
    assert (str(row["document_attachment_id"]), row["attachment_filename"], row["attachment_sha256"]) == (
      world.uploaded[0],
      "faktura-f-1001.pdf",
      "sha256-exact-pdf",
    )
    [sent] = email.calls
    assert (sent.subject, sent.text, sent.html, sent.bcc) == ("Faktura F-1001", "Hej!", "<p>Hej!</p>", ["archive@example.com"])
    [attachment] = sent.attachments or []
    assert (attachment.filename, attachment.content) == ("faktura-f-1001.pdf", b"exact-pdf")
    assert (row["status"], row["provider"], row["provider_message_id"]) == ("sent", "resend", "provider-message-1")
    assert (result.success, result.delivery_id, result.document_id) == (True, world.delivery_id, world.uploaded[0])

  async def test_keeps_the_from_header_unbranded_for_a_company_without_a_brand(self, world: World) -> None:
    email = FakeEmailService(SendEmailResult(success=True, provider="resend"))
    await world.send(email)
    assert world.sender_calls == [world.company]
    [sent] = email.calls
    assert (sent.from_name, sent.from_address, sent.reply_to) == ("Example AB", None, "sender@example.com")

  async def test_rides_the_verified_brand_sender_domain_while_keeping_the_company_display_name(self, world: World) -> None:
    world.sender = BrandSender(from_name="Siffra", from_address="noreply@post.siffra.se", reply_to="support@siffra.se", brand=None)
    email = FakeEmailService(SendEmailResult(success=True, provider="resend"))
    await world.send(email)
    [sent] = email.calls
    assert (sent.from_name, sent.from_address, sent.reply_to) == ("Example AB", "noreply@post.siffra.se", "sender@example.com")

  async def test_does_not_attach_a_from_address_for_an_unverified_brand_sender_domain(self, world: World) -> None:
    world.sender = BrandSender(from_name="Siffra", from_address=None, reply_to="support@siffra.se", brand=None)
    email = FakeEmailService(SendEmailResult(success=True, provider="resend"))
    await world.send(email)
    [sent] = email.calls
    assert (sent.from_name, sent.from_address) == ("Example AB", None)

  async def test_does_not_call_the_provider_when_the_immutable_snapshot_cannot_be_saved(self, world: World, monkeypatch: pytest.MonkeyPatch) -> None:
    async def capture(_session: AsyncSession, _values: Any) -> str:
      raise invoice_deliveries._RpcRefusal("update failed")

    monkeypatch.setattr(invoice_deliveries, "_capture_rpc", capture)
    email = FakeEmailService(SendEmailResult(success=True))
    with pytest.raises(InvoiceDeliverySnapshotError):
      await world.send(email)
    assert email.calls == []
    assert world.deleted == [(world.company, world.uploaded[0])]

  async def test_records_a_failed_provider_attempt_without_changing_the_saved_payload(self, world: World) -> None:
    email = FakeEmailService(
      SendEmailResult(success=False, provider="resend", message_id="provider-returned-on-failure", error="provider rejected the request")
    )
    result = await world.send(email)
    row = await world.delivery()
    assert (row["status"], row["provider"], row["provider_message_id"], row["error_code"]) == ("failed", "resend", None, "provider_failed")
    assert (row["subject"], row["to_addresses"]) == ("Faktura F-1001", ["customer@example.com"])
    assert world.deleted == [(world.company, world.uploaded[0])]
    assert result.success is False

  async def test_surfaces_a_warning_if_a_successful_provider_result_cannot_be_finalized(self, world: World) -> None:
    world.replace_finalize(raises=True)
    result = await world.send(FakeEmailService(SendEmailResult(success=True)))
    assert result.tracking_warning == "finalize_failed"

  async def test_treats_an_unexpected_terminal_delivery_id_as_a_finalize_failure(self, world: World) -> None:
    world.replace_finalize(returns=str(uuid4()))
    result = await world.send(FakeEmailService(SendEmailResult(success=True)))
    assert result.tracking_warning == "finalize_failed"

  async def test_does_not_delete_the_archived_pdf_when_the_failed_terminal_id_is_unexpected(self, world: World) -> None:
    world.replace_finalize(returns=str(uuid4()))
    result = await world.send(FakeEmailService(SendEmailResult(success=False, error="provider rejected the request")))
    assert result.tracking_warning == "failure_record_failed"
    assert world.deleted == []

  async def test_returns_the_reservation_selected_by_the_privileged_rpc(self, session: AsyncSession, company: UUID, user: User, world: World) -> None:
    invoice_id, delivery_id = await world.reserved()
    # The actor's own preparing attempt is the reservation a second call selects.
    assert await reserve_invoice_delivery(session, company_id=company, user_id=user.id, invoice_id=invoice_id) == delivery_id

  async def test_records_manual_delivery_without_inventing_recipient_or_content_details(self, session: AsyncSession, company: UUID, user: User) -> None:
    invoice_id = str(await insert_invoice(session, company, user.id, status="sent", invoice_number="F-1002"))
    sent_at = "2026-07-22T10:30:00.000Z"
    delivery = await record_manual_invoice_delivery(session, company_id=company, user_id=user.id, invoice_id=invoice_id, sent_at=sent_at)
    assert (delivery["channel"], delivery["status"]) == ("manual", "marked_sent")
    row = (await session.execute(text("SELECT * FROM invoice_deliveries WHERE invoice_id = :i"), {"i": invoice_id})).mappings().one()
    assert (str(row["company_id"]), str(row["user_id"]), row["sent_at"]) == (str(company), str(user.id), datetime(2026, 7, 22, 10, 30, tzinfo=UTC))
    assert (row["to_addresses"], row["subject"], row["body_text"], row["document_attachment_id"]) == ([], None, None, None)
