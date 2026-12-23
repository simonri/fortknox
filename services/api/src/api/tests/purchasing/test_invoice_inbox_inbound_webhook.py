"""Ports at f55bc8614 of inbound-webhook.test.ts (57 cases) and inbound-history-payloads.test.ts (5 cases)
(src/extensions/general/invoice-inbox/__tests__): POST /inbound, the Resend inbound webhook.

The TS mocked the Resend calls (verifyInboundWebhook, fetchReceivingEmail, fetchInboundAttachment), uploadAndExtract,
the inbox quota and the history append; the first ones are monkeypatched here, the quota by the harness, and the
history rows are read back from processing_history. Inboxes, owners and the rows the TS queued for its dedupe reads are
real rows. The mail-body PDF renders for real (WeasyPrint), as the TS rendered it with react-pdf.
"""

import base64
import json
from datetime import UTC, datetime
from email.message import EmailMessage
from typing import Any
from uuid import UUID

import pytest
import pytest_asyncio
from api.models.user import User
from api.rate_limit.inbox import InboxLimitResult
from api.settings import settings
from api.supplier_invoices import resend_inbound
from api.supplier_invoices import upload_and_extract as pipeline
from api.supplier_invoices.mail_parser import parse_eml
from api.supplier_invoices.resend_inbound import ResendAttachmentDownload, ResendSignatureError
from api.tests.fixtures.pg import insert_company, insert_user
from api.tests.purchasing.inbox_harness import Quota, body_of, make_request, quota, route
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio

__all__ = ["quota"]

DOMAIN = "arcim.io"
# Resend email ids are UUIDs (processing_history.correlation_id is one).
EMAIL_ID = "6ec3164f-1f59-40e7-acd2-ebedf9c4d56e"
PDF = {"id": "att_1", "filename": "invoice.pdf", "size": 12345, "content_type": "application/pdf", "content_id": "cid1", "content_disposition": "attachment"}
LOGO = {"id": "logo", "filename": "logo.png", "size": 4000, "content_type": "image/png", "content_id": "logo@x", "content_disposition": "inline"}
RECEIPT_TEXT = "Tack för ditt köp hos Exempelbolaget AB. Kvitto nr 4711. Totalt att betala 125,00 kr inklusive moms 25,00 kr. " * 3


FILED_ROW = """
  INSERT INTO invoice_inbox_items (company_id, user_id, status, source, resend_email_id, resend_attachment_id)
  VALUES (:c, :u, 'received', 'email', :e, 'att_1') RETURNING id
"""
BODY_ROW = "INSERT INTO invoice_inbox_items (company_id, user_id, status, source, resend_email_id) VALUES (:c, :u, 'received', 'email', :e) RETURNING id"
OWN_ROW = """
  INSERT INTO invoice_inbox_items (company_id, user_id, status, source, resend_email_id, resend_attachment_id)
  VALUES (:c, :u, 'received', 'email', :e, :a)
"""


FWD_EML = {**PDF, "id": "att_eml", "content_type": "message/rfc822", "filename": "fwd.eml"}


def just_now() -> str:
  return datetime.now(UTC).isoformat()


def mixed_eml(*parts: tuple[str, str]) -> bytes:
  """A forwarded mail with a text body and the given (content type, file name) attachments."""
  lines = [
    "From: Leverantor <faktura@supplier.example>",
    "To: anna@example.se",
    "Subject: Fakturor",
    "Date: Thu, 18 Sep 2026 14:03:00 +0200",
    "Message-ID: <inner-2@supplier.example>",
    "MIME-Version: 1.0",
    'Content-Type: multipart/mixed; boundary="B2"',
    "",
    "--B2",
    "Content-Type: text/plain; charset=utf-8",
    "",
    "Se bifogade fakturor.",
  ]
  for content_type, name in parts:
    lines += [
      "--B2",
      f'Content-Type: {content_type}; name="{name}"',
      "Content-Transfer-Encoding: base64",
      f'Content-Disposition: attachment; filename="{name}"',
      "",
      base64.b64encode(f"%PDF-1.4 {name}".encode()).decode("ascii"),
    ]
  return "\r\n".join([*lines, "--B2--", ""]).encode()


def received_event(**over: Any) -> dict[str, Any]:
  data = {
    "email_id": EMAIL_ID,
    "created_at": "2026-04-20T10:00:00Z",
    "from": "billing@supplier.com",
    "to": ["acme-ab-x7f2@arcim.io"],
    "subject": "Invoice #5678",
    "message_id": "<msg-id@supplier.com>",
    "attachments": [PDF],
    **over,
  }
  return {"type": "email.received", "created_at": "2026-04-20T10:00:00Z", "data": data}


class Resend:
  """The Resend seams and uploadAndExtract as vi.fn()s."""

  def __init__(self, monkeypatch: pytest.MonkeyPatch) -> None:
    self.event: Any = received_event()
    self.verify_error: Exception | None = None
    self.email: dict[str, Any] = {"html": None, "text": "Body", "attachments": [PDF]}
    self.downloads: dict[str, ResendAttachmentDownload | Exception] = {}
    self.download_calls: list[str] = []
    self.uploads: list[dict[str, Any]] = []
    self.upload_error: Exception | None = None
    self.upload_side: Any = None
    self.upload_results: list[dict[str, Any]] = []
    self.fetch_calls: list[str | None] = []
    self.cid_html: str | Exception | None = None

    def verify(_raw: str, _headers: Any) -> Any:
      if self.verify_error is not None:
        raise self.verify_error
      return self.event

    async def fetch_email(_email_id: str, *, html_format: str | None = None) -> dict[str, Any]:
      self.fetch_calls.append(html_format)
      if html_format == "cid":
        if isinstance(self.cid_html, Exception):
          raise self.cid_html
        return {**self.email, "html": self.cid_html}
      return self.email

    async def fetch_attachment(_email_id: str, attachment_id: str) -> ResendAttachmentDownload:
      self.download_calls.append(attachment_id)
      found = self.downloads.get(attachment_id) or ResendAttachmentDownload(attachment_id, "invoice.pdf", "application/pdf", b"%PDF-1.4\n")
      if isinstance(found, Exception):
        raise found
      return found

    async def upload(
      _session: Any, user_id: str, company_id: str, file: dict[str, Any], source: str, meta: dict[str, Any] | None = None, *_: Any
    ) -> dict[str, Any]:
      self.uploads.append({"user_id": user_id, "company_id": company_id, "file": file, "source": source, "meta": meta or {}})
      if self.upload_side is not None:
        await self.upload_side(_session, company_id, meta or {})
      if self.upload_error is not None:
        raise self.upload_error
      if self.upload_results:
        return self.upload_results.pop(0)
      return {"inbox_item_id": f"item-{len(self.uploads)}"}

    monkeypatch.setattr(resend_inbound, "verify_inbound_webhook", verify)
    monkeypatch.setattr(resend_inbound, "fetch_receiving_email", fetch_email)
    monkeypatch.setattr(resend_inbound, "fetch_inbound_attachment", fetch_attachment)
    monkeypatch.setattr(pipeline, "upload_and_extract", upload)
    monkeypatch.setattr(settings, "MAIL_INBOUND_DOMAIN", DOMAIN)


@pytest.fixture
def resend(monkeypatch: pytest.MonkeyPatch, quota: Quota) -> Resend:
  return Resend(monkeypatch)


async def post(session: AsyncSession) -> Any:
  return await route("POST", "/inbound")(make_request("POST", "/inbound", {}, state={"async_session": session}), None)


async def inbox(session: AsyncSession, company: UUID, local_part: str = "acme-ab-x7f2") -> str:
  return str(
    (
      await session.execute(
        text("UPDATE company_inboxes SET local_part = :l WHERE company_id = :c AND status = 'active' RETURNING id"), {"c": company, "l": local_part}
      )
    ).scalar_one()
  )


async def other_company(session: AsyncSession, local_part: str) -> tuple[UUID, UUID]:
  owner = await insert_user(session)
  company = await insert_company(session, owner)
  await inbox(session, company, local_part)
  return company, owner


async def items(session: AsyncSession, company: UUID) -> list[dict[str, Any]]:
  rows = await session.execute(text("SELECT * FROM invoice_inbox_items WHERE company_id = :c ORDER BY created_at"), {"c": company})
  return [dict(r) for r in rows.mappings()]


async def mail_records(session: AsyncSession, company: UUID, event_type: str = "InboundMailReceived") -> list[dict[str, Any]]:
  rows = await session.execute(
    text("SELECT payload, correlation_id FROM processing_history WHERE company_id = :c AND event_type = :t ORDER BY occurred_at"),
    {"c": company, "t": event_type},
  )
  return [{**r[0], "_correlation": str(r[1])} for r in rows.all()]


@pytest_asyncio.fixture
async def acme(session: AsyncSession, company: UUID) -> str:
  return await inbox(session, company)


class TestInbound:
  async def test_returns_503_when_resend_inbound_domain_is_not_set(self, session: AsyncSession, resend: Resend, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "MAIL_INBOUND_DOMAIN", "")
    assert (await post(session)).status_code == 503

  async def test_returns_401_when_signature_verification_fails(self, session: AsyncSession, resend: Resend) -> None:
    resend.verify_error = ResendSignatureError("bad sig")
    assert (await post(session)).status_code == 401

  async def test_ignores_non_received_events_with_200(self, session: AsyncSession, resend: Resend) -> None:
    resend.event = {"type": "email.sent", "created_at": "", "data": {}}
    response = await post(session)
    assert (response.status_code, body_of(response)) == (200, {"data": {"ignored": "email.sent"}})

  async def test_returns_404_when_no_recipient_matches_our_domain(self, session: AsyncSession, resend: Resend) -> None:
    resend.event = received_event(to=["random@contoso.com"])
    response = await post(session)
    assert (response.status_code, body_of(response)) == (404, {"error": "No matching recipient"})

  async def test_files_on_the_shared_address_when_another_recipient_is_on_an_outside_domain(
    self, session: AsyncSession, company: UUID, acme: str, resend: Resend
  ) -> None:
    resend.event = received_event(to=["acme-ab-x7f2@arcim.io", "faktura@hansbolag.example"], attachments=[])
    resend.email = {"html": None, "text": "Body", "attachments": []}
    response = await post(session)
    assert (response.status_code, body_of(response)["data"]["reason"]) == (200, "email_body")
    assert [u["company_id"] for u in resend.uploads] == [str(company)]

  async def test_ignores_domain_updated_events(self, session: AsyncSession, resend: Resend) -> None:
    resend.event = {"type": "domain.updated", "created_at": "2026-07-01T10:00:00Z", "data": {"id": "rd_123", "status": "verified", "records": []}}
    response = await post(session)
    assert (response.status_code, body_of(response)) == (200, {"data": {"ignored": "domain.updated"}})

  async def test_returns_404_when_the_address_is_not_in_company_inboxes(self, session: AsyncSession, resend: Resend) -> None:
    resend.event = received_event(to=["unknown-inbox@arcim.io"])
    response = await post(session)
    assert (response.status_code, body_of(response)) == (404, {"error": "Address not found"})

  async def test_routes_a_lev_plus_address_to_the_base_inbox_and_hints_supplier_invoice(
    self, session: AsyncSession, company: UUID, acme: str, resend: Resend
  ) -> None:
    resend.event = received_event(to=["acme-ab-x7f2+lev@arcim.io"])
    assert (await post(session)).status_code == 200
    assert resend.uploads[0]["meta"]["kindHint"] == "supplier_invoice"
    record = (await mail_records(session, company))[0]
    assert (record["tags"], record["kind_hint"], record["tag_conflict"]) == (["lev"], "supplier_invoice", False)

  async def test_routes_an_unknown_plus_tag_with_no_kind_hint_instead_of_dropping_the_mail(
    self, session: AsyncSession, company: UUID, acme: str, resend: Resend
  ) -> None:
    resend.event = received_event(to=["acme-ab-x7f2+faktura@arcim.io"])
    assert (await post(session)).status_code == 200
    assert resend.uploads[0]["meta"]["kindHint"] is None

  async def test_returns_410_when_the_address_is_deprecated(self, session: AsyncSession, company: UUID, acme: str, resend: Resend) -> None:
    await session.execute(text("UPDATE company_inboxes SET status = 'deprecated' WHERE company_id = :c"), {"c": company})
    response = await post(session)
    assert (response.status_code, body_of(response)) == (410, {"error": "Address no longer active"})

  async def test_files_mail_sent_to_a_previous_address_a_rename_kept(self, session: AsyncSession, company: UUID, resend: Resend) -> None:
    await session.execute(
      text("INSERT INTO company_inboxes (company_id, local_part, slug_seed, status) VALUES (:c, 'acme-ab-x7f2', 'acme-ab', 'previous')"), {"c": company}
    )
    response = await post(session)
    assert response.status_code == 200
    assert [u["company_id"] for u in resend.uploads] == [str(company)]

  async def test_skips_already_processed_attachments(self, session: AsyncSession, company: UUID, user: User, acme: str, resend: Resend) -> None:
    existing = (
      await session.execute(
        text(FILED_ROW),
        {"c": company, "u": user.id, "e": EMAIL_ID},
      )
    ).scalar_one()
    response = await post(session)
    assert response.status_code == 200
    result = body_of(response)["data"]["results"][0]
    assert (result["duplicate"], result["inbox_item_id"]) == (True, str(existing))
    assert resend.download_calls == []

  async def test_returns_500_when_the_company_has_no_created_by_owner(
    self, session: AsyncSession, company: UUID, acme: str, resend: Resend, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    # companies.created_by is NOT NULL here; the TS queued `{ data: null }` for the owner read.
    from api.documents import repository
    from api.supplier_invoices import inbox_inbound_route

    real = repository.fetch

    async def no_owner(s: Any, sql: str, params: Any = None) -> Any:
      if sql.startswith("SELECT created_by FROM companies"):
        return repository.Fetched(rows=[])
      return await real(s, sql, params)

    monkeypatch.setattr(inbox_inbound_route.repository, "fetch", no_owner)
    response = await post(session)
    assert (response.status_code, body_of(response)) == (500, {"error": "Company owner missing"})

  async def test_renders_the_mail_body_to_a_pdf_underlag_when_the_mail_has_no_attachments(
    self, session: AsyncSession, company: UUID, acme: str, resend: Resend
  ) -> None:
    resend.event = received_event(attachments=[])
    resend.email = {"html": "<p>" + RECEIPT_TEXT + "</p>", "text": RECEIPT_TEXT, "attachments": []}
    response = await post(session)
    data = body_of(response)["data"]
    assert (data["processed"], data["reason"], data["inbox_item_id"]) == (1, "email_body", "item-1")
    upload = resend.uploads[0]
    assert (upload["file"]["type"], upload["file"]["name"], upload["source"]) == ("application/pdf", "mail-Invoice__5678.pdf", "email")
    assert upload["file"]["buffer"].startswith(b"%PDF")
    assert upload["meta"]["resendEmailId"] == EMAIL_ID and "resendAttachmentId" not in upload["meta"]

  async def test_files_the_body_not_the_logos_when_a_forwarded_receipt_carries_only_signature_images(
    self, session: AsyncSession, company: UUID, acme: str, resend: Resend
  ) -> None:
    resend.email = {"html": None, "text": RECEIPT_TEXT, "attachments": [LOGO]}
    data = body_of(await post(session))["data"]
    assert data["reason"] == "email_body"
    assert resend.download_calls == []
    record = (await mail_records(session, company))[0]
    assert record["attachments"] == [{"id": "logo", "outcome": "ignored", "reason": "signature_image", "mime": "image/png"}]

  async def test_keeps_the_guard_for_a_mail_whose_only_attachments_are_signature_images_and_whose_text_is_a_note(
    self, session: AsyncSession, company: UUID, acme: str, resend: Resend
  ) -> None:
    resend.email = {"html": None, "text": "Skickat från min iPhone", "attachments": [LOGO]}
    data = body_of(await post(session))["data"]
    assert data == {"processed": 0, "reason": "no_attachments"}
    rows = await items(session, company)
    assert rows[0]["error_message"] == "Mejlet innehöll bara signaturbilder och ingen mejltext att spara som underlag"

  async def test_files_the_document_attachment_and_ignores_the_signature_image_next_to_it(
    self, session: AsyncSession, company: UUID, acme: str, resend: Resend
  ) -> None:
    resend.email = {"html": None, "text": "Body", "attachments": [PDF, LOGO]}
    data = body_of(await post(session))["data"]
    assert data["processed"] == 1
    assert resend.download_calls == ["att_1"]
    outcomes = (await mail_records(session, company))[0]["attachments"]
    assert [o["outcome"] for o in outcomes] == ["ignored", "filed"]

  async def test_applies_the_same_rule_inside_a_gmail_forward_as_attachment_eml_whose_body_is_the_receipt(
    self, session: AsyncSession, company: UUID, acme: str, resend: Resend
  ) -> None:
    # The forwarded mail arrives as one message/rfc822 attachment; inside it the receipt is the HTML body and the only
    # part is the sender's logo.
    eml_attachment = {
      "id": "att_eml",
      "filename": "Ditt kvitto.eml",
      "size": 4_000,
      "content_type": "message/rfc822",
      "content_id": None,
      "content_disposition": "attachment",
    }
    resend.event = received_event(subject="Fwd: Ditt kvitto", attachments=[eml_attachment])
    resend.email = {"html": None, "text": "", "attachments": [eml_attachment]}
    receipt_html = (
      "<div>Spotify Premium 119,00 kr<br>Moms 25% 23,80 kr<br>Totalt 119,00 kr<br>"
      + "Ordernummer 4711-2026<br>Betalt med kort som slutar på 1234<br>"
      + "Spotify AB, Regeringsgatan 19, 111 53 Stockholm, org.nr 556703-7485</div>"
      + '<img src="cid:logo@spotify">'
    )
    logo = base64.b64encode(bytes([0x89, 0x50, 0x4E, 0x47, 0x0D, 0x0A, 0x1A, 0x0A, 0, 0, 0, 0])).decode("ascii")
    eml_lines = [
      "From: Spotify <no-reply@spotify.com>",
      "To: anna@example.se",
      "Subject: Ditt kvitto",
      "Date: Thu, 18 Sep 2026 14:03:00 +0200",
      "Message-ID: <inner-1@spotify.com>",
      "MIME-Version: 1.0",
      'Content-Type: multipart/related; boundary="B1"',
      "",
      "--B1",
      "Content-Type: text/html; charset=utf-8",
      "",
      receipt_html,
      "--B1",
      'Content-Type: image/png; name="logo.png"',
      "Content-Transfer-Encoding: base64",
      "Content-ID: <logo@spotify>",
      'Content-Disposition: inline; filename="logo.png"',
      "",
      logo,
      "--B1--",
      "",
    ]
    eml = "\r\n".join(eml_lines).encode("utf-8")
    resend.downloads["att_eml"] = ResendAttachmentDownload("att_eml", "Ditt kvitto.eml", "message/rfc822", eml)
    data = body_of(await post(session))["data"]
    assert data["results"] == [{"attachment_id": "att_eml", "inbox_item_id": "item-1"}]
    assert await items(session, company) == []
    upload = resend.uploads[0]
    assert upload["file"]["type"] == "application/pdf"
    # Named and attributed after the forwarded mail, not the forward.
    assert upload["file"]["name"] == "mail-Ditt_kvitto.pdf"
    # mailparser quotes the display name.
    assert upload["meta"]["from"] == '"Spotify" <no-reply@spotify.com>'
    assert upload["meta"]["subject"] == "Ditt kvitto"
    assert upload["meta"]["resendAttachmentId"] == "att_eml"
    record = (await mail_records(session, company))[0]
    assert record["outcome"] == "attachments"
    assert record["attachments"] == [
      {"id": "att_eml#0", "outcome": "ignored", "reason": "signature_image", "mime": "image/png"},
      {"id": "att_eml", "outcome": "filed", "inbox_item_id": "item-1"},
    ]

  async def test_still_files_an_inline_image_that_is_large_enough_to_be_a_receipt_photo(
    self, session: AsyncSession, company: UUID, acme: str, resend: Resend
  ) -> None:
    photo = {**LOGO, "id": "photo", "size": 2_000_000}
    resend.email = {"html": None, "text": "", "attachments": [photo]}
    resend.downloads["photo"] = ResendAttachmentDownload("photo", "IMG_1.jpg", "image/jpeg", b"\xff\xd8\xff" + b"0" * 100)
    data = body_of(await post(session))["data"]
    assert data["results"] == [{"attachment_id": "photo", "inbox_item_id": "item-1"}]

  async def test_keeps_the_error_row_for_a_no_attachment_mail_with_an_empty_body(self, session: AsyncSession, company: UUID, acme: str, resend: Resend) -> None:
    resend.event = received_event(attachments=[])
    resend.email = {"html": None, "text": "", "attachments": []}
    assert body_of(await post(session))["data"] == {"processed": 0, "reason": "no_attachments"}
    rows = await items(session, company)
    assert (rows[0]["status"], rows[0]["error_message"], rows[0]["raw_email_payload"]) == (
      "error",
      "Email had no attachments",
      {"messageId": "<msg-id@supplier.com>"},
    )

  async def test_does_not_duplicate_the_body_document_when_resend_retries_the_webhook(
    self, session: AsyncSession, company: UUID, user: User, acme: str, resend: Resend
  ) -> None:
    existing = (
      await session.execute(
        text("INSERT INTO invoice_inbox_items (company_id, user_id, status, source, resend_email_id) VALUES (:c, :u, 'received', 'email', :e) RETURNING id"),
        {"c": company, "u": user.id, "e": EMAIL_ID},
      )
    ).scalar_one()
    resend.email = {"html": None, "text": RECEIPT_TEXT, "attachments": []}
    data = body_of(await post(session))["data"]
    assert data == {"processed": 0, "reason": "email_body_duplicate", "inbox_item_id": str(existing)}
    assert resend.uploads == []

  async def test_falls_back_to_the_error_row_when_the_body_document_upload_fails(self, session: AsyncSession, company: UUID, acme: str, resend: Resend) -> None:
    resend.email = {"html": None, "text": RECEIPT_TEXT, "attachments": []}
    resend.upload_error = RuntimeError("storage down")
    assert body_of(await post(session))["data"] == {"processed": 0, "reason": "no_attachments"}
    assert (await items(session, company))[0]["error_message"] == "Email had no attachments"

  async def test_accepts_a_text_html_attachment_and_wraps_it_into_a_full_document(
    self, session: AsyncSession, company: UUID, acme: str, resend: Resend
  ) -> None:
    resend.email = {"html": None, "text": "Body", "attachments": [{**PDF, "id": "att_html", "content_type": "text/html", "filename": "faktura.html"}]}
    resend.downloads["att_html"] = ResendAttachmentDownload("att_html", "faktura.html", "text/html", b"<table><tr><td>Att betala 125 kr</td></tr></table>")
    assert body_of(await post(session))["data"]["processed"] == 1
    sent = resend.uploads[0]["file"]
    assert sent["type"] == "text/html"
    assert sent["buffer"].startswith(b"<!doctype html>\n<html>")
    assert b"Att betala 125 kr" in sent["buffer"]

  async def test_still_rejects_attachment_types_outside_the_email_allowlist_keeping_the_sender_kind_hint_on_the_error_row(
    self, session: AsyncSession, company: UUID, acme: str, resend: Resend
  ) -> None:
    resend.event = received_event(to=["acme-ab-x7f2+ver@arcim.io"])
    resend.downloads["att_1"] = ResendAttachmentDownload("att_1", "data.zip", "application/zip", b"PK")
    data = body_of(await post(session))["data"]
    assert data["results"] == [{"attachment_id": "att_1", "error": "Unsupported type application/zip"}]
    row = (await items(session, company))[0]
    assert (row["status"], row["kind_hint"], row["error_message"]) == ("error", "receipt", "Avvisad: filtypen application/zip stöds inte")
    assert row["raw_email_payload"] == {"messageId": "<msg-id@supplier.com>", "attachment_name": "data.zip", "mime": "application/zip"}


BOOKING_LOGOS = [
  {
    "id": att_id,
    "filename": None,
    "size": size,
    "content_type": content_type,
    "content_id": f"<{cid}@MIME-Lite-HTML-1.25>",
    "content_disposition": "attachment",
  }
  for att_id, size, content_type, cid in (
    ("att_logo", 2_969, "image/png", "dc40"),
    ("att_icon", 935, "image/png", "55a4"),
    ("att_spacer", 1_097, "image/gif", "c82c"),
  )
]
BOOKING_RECEIPT = (
  "---------- Forwarded message ---------\nFrån: Booking.com <noreply@booking.example>\nSubject: Betalning genomförd\n\n"
  + "Betalning genomförd\nBokningsnummer 5123456789\nHotell Exempel, Stockholm\n"
  + "Incheckning 2 nov. 2026, utcheckning 4 nov. 2026\nBelopp SEK 2 450\nBetalt med Visa som slutar på 1234"
)
_BOOKING_BODY = "<div>" + BOOKING_RECEIPT.replace("\n", "<br>") + "</div>"
# Resend's default HTML: the references rewritten to data: URIs. This is the form the body document embeds.
BOOKING_DATA_URI_HTML = (
  f'<img src="data:image/png;base64,iVBORw0KGgo=">{_BOOKING_BODY}' + '<img src="data:image/png;base64,iVBORw0KGgo="><img src="data:image/gif;base64,R0lGODlh">'
)
# html_format=cid: the HTML as received.
BOOKING_CID_HTML = f'<img src="cid:dc40@MIME-Lite-HTML-1.25">{_BOOKING_BODY}<img src="cid:55a4@MIME-Lite-HTML-1.25"><img src="cid:c82c@MIME-Lite-HTML-1.25">'


def embedded_files(pdf_bytes: bytes) -> dict[str, bytes]:
  import pypdfium2 as pdfium

  pdf = pdfium.PdfDocument(pdf_bytes)
  return {pdf.get_attachment(i).get_name(): bytes(pdf.get_attachment(i).get_data()) for i in range(pdf.count_attachments())}


def ignored_logo(att_id: str, mime: str) -> dict[str, str]:
  return {"id": att_id, "outcome": "ignored", "reason": "signature_image", "mime": mime}


class TestLogosMarkedAttachmentButEmbeddedByCid:
  """A receipt whose logos are marked attachment but embedded by cid (Booking.com, 2026-10-28): MIME::Lite::HTML gives
  every part its HTML shows a content id, `Content-Disposition: attachment` and no filename."""

  @pytest.fixture(autouse=True)
  def _booking(self, resend: Resend) -> None:
    resend.event = received_event(**{"from": "anna@example.se"}, subject="Fwd: Betalning genomförd", attachments=BOOKING_LOGOS)
    resend.email = {"html": BOOKING_DATA_URI_HTML, "text": BOOKING_RECEIPT, "attachments": BOOKING_LOGOS}
    resend.cid_html = BOOKING_CID_HTML

  async def test_files_the_body_as_one_document_and_none_of_the_logos(self, session: AsyncSession, company: UUID, acme: str, resend: Resend) -> None:
    response = await post(session)
    assert (response.status_code, body_of(response)["data"]) == (200, {"processed": 1, "reason": "email_body", "inbox_item_id": "item-1"})
    assert resend.fetch_calls == [None, "cid"]
    # No logo downloaded, no attachment-<id> row.
    assert resend.download_calls == []
    assert await items(session, company) == []
    assert len(resend.uploads) == 1
    upload = resend.uploads[0]
    assert (upload["file"]["type"], upload["file"]["name"]) == ("application/pdf", "mail-Fwd__Betalning_genomf_rd.pdf")
    assert upload["meta"]["bodyText"] == BOOKING_RECEIPT
    # The archive keeps the form it always had: only the classification read the cid form.
    assert embedded_files(upload["file"]["buffer"])["original.html"].decode() == BOOKING_DATA_URI_HTML
    record = (await mail_records(session, company))[0]
    assert (record["outcome"], record["inbox_item_id"], record["attachment_count"]) == ("email_body", "item-1", 3)
    assert record["attachments"] == [ignored_logo("att_logo", "image/png"), ignored_logo("att_icon", "image/png"), ignored_logo("att_spacer", "image/gif")]

  async def test_still_files_a_small_image_the_html_does_not_embed(self, session: AsyncSession, company: UUID, acme: str, resend: Resend) -> None:
    # Gmail gives real attachments a content id too.
    attached = {**BOOKING_LOGOS[0], "id": "att_png", "filename": "kvitto.png", "size": 30_000, "content_id": "<f_lk3j2l1>"}
    resend.event = received_event(attachments=[attached])
    resend.email = {"html": BOOKING_DATA_URI_HTML, "text": "Se bifogat kvitto.", "attachments": [attached]}
    resend.cid_html = "<p>Se bifogat kvitto.</p>"
    resend.downloads["att_png"] = ResendAttachmentDownload("att_png", "kvitto.png", "image/png", b"\x89PNG")
    data = body_of(await post(session))["data"]
    assert data["results"] == [{"attachment_id": "att_png", "inbox_item_id": "item-1"}]
    assert resend.download_calls == ["att_png"]

  async def test_classifies_by_disposition_as_before_when_the_cid_form_cannot_be_fetched(
    self, session: AsyncSession, company: UUID, acme: str, resend: Resend, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    from api.supplier_invoices import inbox_inbound_route

    warned: list[str] = []
    monkeypatch.setattr(inbox_inbound_route.extension_log, "warn", lambda message, *_: warned.append(message))
    resend.email = {**resend.email, "attachments": BOOKING_LOGOS[:1]}
    resend.cid_html = RuntimeError("Resend 503")
    resend.downloads["att_logo"] = ResendAttachmentDownload("att_logo", "attachment-att_logo", "image/png", b"\x89PNG")
    response = await post(session)
    # A logo filed is visible and discardable; a mail lost is not.
    assert response.status_code == 200
    assert body_of(response)["data"]["results"] == [{"attachment_id": "att_logo", "inbox_item_id": "item-1"}]
    assert warned == ["[invoice-inbox/inbound] cid-form fetch failed:"]

  async def test_applies_the_same_rule_inside_a_forwarded_eml_where_mailparser_marks_the_embedded_parts_related(
    self, session: AsyncSession, company: UUID, acme: str, resend: Resend
  ) -> None:
    eml_attachment = {**FWD_EML, "filename": "Betalning genomförd.eml", "size": 6_000, "content_id": None}
    resend.event = received_event(subject="Fwd: Betalning genomförd", attachments=[eml_attachment])
    resend.email = {"html": "", "text": "", "attachments": [eml_attachment]}
    png = base64.b64encode(b"\x89PNG\r\n\x1a\n\0\0\0\0").decode("ascii")
    images = [
      line
      for logo in BOOKING_LOGOS
      for line in (
        "--B1",
        f"Content-Type: {logo['content_type']}",
        "Content-Transfer-Encoding: base64",
        f"Content-ID: {logo['content_id']}",
        "Content-Disposition: attachment",
        "",
        png,
      )
    ]
    eml = "\r\n".join(
      [
        "From: Booking.com <noreply@booking.example>",
        "To: anna@example.se",
        "Subject: Betalning genomförd",
        "Date: Wed, 28 Oct 2026 21:00:00 +0100",
        "Message-ID: <inner-booking@booking.example>",
        "MIME-Version: 1.0",
        'Content-Type: multipart/related; boundary="B1"',
        "",
        "--B1",
        "Content-Type: text/html; charset=utf-8",
        "",
        BOOKING_CID_HTML,
        *images,
        "--B1--",
        "",
      ]
    )
    resend.downloads["att_eml"] = ResendAttachmentDownload("att_eml", "Betalning genomförd.eml", "message/rfc822", eml.encode())
    data = body_of(await post(session))["data"]
    assert data["results"] == [{"attachment_id": "att_eml", "inbox_item_id": "item-1"}]
    assert await items(session, company) == []
    # The outer mail has no image of its own: no cid-form fetch.
    assert resend.fetch_calls == [None]
    assert resend.uploads[0]["file"]["name"] == "mail-Betalning_genomf_rd.pdf"
    assert (await mail_records(session, company))[0]["attachments"] == [
      ignored_logo("att_eml#0", "image/png"),
      ignored_logo("att_eml#1", "image/png"),
      ignored_logo("att_eml#2", "image/gif"),
      {"id": "att_eml", "outcome": "filed", "inbox_item_id": "item-1"},
    ]


def part(att_id: str, filename: str | None, content_type: str, size: int = 900) -> dict[str, Any]:
  return {"id": att_id, "filename": filename, "size": size, "content_type": content_type, "content_id": None, "content_disposition": "attachment"}


ICS = part("att_ics", "bokning.ics", "text/calendar")
ICS_DOWNLOAD = ResendAttachmentDownload("att_ics", "bokning.ics", "text/calendar", b"\0" * 8)
# A booking confirmation: the receipt is the body, the only attachment a calendar invite.
BOOKING_CONFIRMATION = (
  "Tack för din bokning! Bokningsnummer 4711. Tjänst: Klippning herr, 45 minuter. "
  + "Datum 2026-04-24 kl 10:00. Pris 450,00 kr varav moms 90,00 kr. Betalt med kort. "
  + "Avbokning senast 24 timmar innan. Välkommen!"
)


class TestOnlyAttachmentRefused:
  """A mail whose only attachment is refused (feedback seq 957595)."""

  @pytest.fixture(autouse=True)
  def _confirmation(self, resend: Resend) -> None:
    resend.event = received_event(attachments=[ICS])
    resend.email = {"html": None, "text": BOOKING_CONFIRMATION, "attachments": [ICS]}
    resend.downloads["att_ics"] = ICS_DOWNLOAD

  async def test_files_the_body_as_one_document_next_to_the_refused_ics(self, session: AsyncSession, company: UUID, acme: str, resend: Resend) -> None:
    response = await post(session)
    assert response.status_code == 200
    assert body_of(response)["data"] == {
      "processed": 2,
      "reason": "email_body",
      "inbox_item_id": "item-1",
      "results": [{"attachment_id": "att_ics", "error": "Unsupported type text/calendar"}],
    }
    # Exactly one document: the body, rendered to a PDF.
    assert len(resend.uploads) == 1
    upload = resend.uploads[0]
    assert (upload["company_id"], upload["source"], upload["file"]["type"]) == (str(company), "email", "application/pdf")
    assert "resendAttachmentId" not in upload["meta"]
    # The refusal stays visible as its own error row.
    [rejection] = await items(session, company)
    assert (rejection["status"], rejection["resend_attachment_id"]) == ("error", "att_ics")
    record = (await mail_records(session, company))[0]
    assert (record["outcome"], record["inbox_item_id"]) == ("email_body", "item-1")
    assert record["attachments"] == [
      {"id": "att_ics", "outcome": "rejected", "reason": "unsupported_type", "mime": "text/calendar", "inbox_item_id": str(rejection["id"])}
    ]

  async def test_does_not_duplicate_the_body_document_when_resend_redelivers_before_the_attachment_row_exists(
    self, session: AsyncSession, company: UUID, user: User, acme: str, resend: Resend
  ) -> None:
    body_item = (await session.execute(text(BODY_ROW), {"c": company, "u": user.id, "e": EMAIL_ID})).scalar_one()
    data = body_of(await post(session))["data"]
    assert (data["processed"], data["reason"], data["inbox_item_id"]) == (1, "email_body_duplicate", str(body_item))
    assert resend.uploads == []

  async def test_does_not_file_the_body_next_to_a_filed_pdf(self, session: AsyncSession, company: UUID, acme: str, resend: Resend) -> None:
    resend.email = {"html": None, "text": BOOKING_CONFIRMATION, "attachments": [PDF]}
    data = body_of(await post(session))["data"]
    assert data == {"processed": 1, "results": [{"attachment_id": "att_1", "inbox_item_id": "item-1"}]}
    assert [(u["file"]["type"], u["meta"]["resendAttachmentId"]) for u in resend.uploads] == [("application/pdf", "att_1")]

  async def test_keeps_only_the_error_row_when_the_body_next_to_the_refused_file_is_a_short_note(
    self, session: AsyncSession, company: UUID, acme: str, resend: Resend
  ) -> None:
    resend.email = {"html": None, "text": "Se bifogad fil.", "attachments": [ICS]}
    assert "reason" not in body_of(await post(session))["data"]
    assert resend.uploads == []
    assert len(await items(session, company)) == 1


class TestSeveralRecipients:
  async def test_files_a_mail_sent_to_lev_and_ver_of_the_same_inbox_once_with_no_kind_hint(
    self, session: AsyncSession, company: UUID, acme: str, resend: Resend
  ) -> None:
    resend.event = received_event(to=["acme-ab-x7f2+lev@arcim.io", "acme-ab-x7f2+ver@arcim.io"])
    assert body_of(await post(session))["data"]["processed"] == 1
    assert len(resend.uploads) == 1 and resend.uploads[0]["meta"]["kindHint"] is None
    record = (await mail_records(session, company))[0]
    assert (record["tags"], record["tag_conflict"], record["kind_hint"]) == (["lev", "ver"], True, None)

  async def test_counts_a_sender_typed_tag_without_storing_it(self, session: AsyncSession, company: UUID, acme: str, resend: Resend) -> None:
    resend.event = received_event(to=["acme-ab-x7f2+198001011234@arcim.io"])
    assert (await post(session)).status_code == 200
    record = (await mail_records(session, company))[0]
    assert (record["tags"], record["unknown_tag_count"]) == ([], 1)

  async def test_files_a_mail_addressed_to_two_inboxes_once_per_inbox_deduped_per_company(
    self, session: AsyncSession, company: UUID, acme: str, resend: Resend
  ) -> None:
    other, other_owner = await other_company(session, "beta-ab-k3m9")
    resend.event = received_event(to=["acme-ab-x7f2@arcim.io", "beta-ab-k3m9@arcim.io"])
    data = body_of(await post(session))["data"]
    assert data["processed"] == 2
    assert [t["company_id"] for t in data["targets"]] == [str(company), str(other)]
    assert [(u["company_id"], u["user_id"]) for u in resend.uploads][1] == (str(other), str(other_owner))
    assert len(await mail_records(session, company)) == 1 and len(await mail_records(session, other)) == 1

  async def test_hands_the_whole_mail_back_when_one_of_its_inboxes_is_over_the_minute_cap(
    self, session: AsyncSession, company: UUID, acme: str, resend: Resend, quota: Quota
  ) -> None:
    other, _ = await other_company(session, "beta-ab-q9z1")
    quota.results = [InboxLimitResult(ok=True), InboxLimitResult(ok=False, retry_after_sec=60, scope="minute")]
    resend.event = received_event(to=["acme-ab-x7f2@arcim.io", "beta-ab-q9z1@arcim.io"], created_at=just_now())
    assert (await post(session)).status_code == 429
    assert quota.calls == [company, other]
    assert resend.uploads == []
    assert await mail_records(session, company) == [] and await mail_records(session, other) == []

  async def test_skips_a_retired_address_in_the_list_and_still_files_for_the_active_one(
    self, session: AsyncSession, company: UUID, acme: str, resend: Resend
  ) -> None:
    old, _ = await other_company(session, "retired-ab-0000")
    await session.execute(text("UPDATE company_inboxes SET status = 'deprecated' WHERE company_id = :c"), {"c": old})
    resend.event = received_event(to=["retired-ab-0000@arcim.io", "acme-ab-x7f2@arcim.io"])
    data = body_of(await post(session))["data"]
    assert data["processed"] == 1
    assert [u["company_id"] for u in resend.uploads] == [str(company)]

  async def test_lets_a_resend_redelivery_replace_a_transient_error_row_and_file_the_attachment(
    self, session: AsyncSession, company: UUID, user: User, acme: str, resend: Resend
  ) -> None:
    transient = (
      await session.execute(
        text("""
          INSERT INTO invoice_inbox_items (company_id, user_id, status, source, resend_email_id, resend_attachment_id, raw_email_payload)
          VALUES (:c, :u, 'error', 'email', :e, 'att_1', CAST('{"transient": true}' AS jsonb)) RETURNING id
        """),
        {"c": company, "u": user.id, "e": EMAIL_ID},
      )
    ).scalar_one()
    data = body_of(await post(session))["data"]
    assert data["results"] == [{"attachment_id": "att_1", "inbox_item_id": "item-1"}]
    assert (await session.execute(text("SELECT count(*) FROM invoice_inbox_items WHERE id = :id"), {"id": transient})).scalar_one() == 0
    outcome = (await mail_records(session, company))[0]["attachments"][0]
    assert (outcome["outcome"], outcome["replaced_item_id"]) == ("filed", str(transient))

  async def test_processes_five_inboxes_per_mail_and_records_the_rest_as_not_processed(self, session: AsyncSession, resend: Resend) -> None:
    companies = [(await other_company(session, f"co{i}-ab-abcd"))[0] for i in range(7)]
    resend.event = received_event(to=[f"co{i}-ab-abcd@arcim.io" for i in range(7)])
    data = body_of(await post(session))["data"]
    assert [t["company_id"] for t in data["targets"]] == [str(c) for c in companies[:5]]
    assert len(resend.uploads) == 5
    assert data["deferred"] == [{"company_id": str(c), "reason": "fan_out_capped"} for c in companies[5:]]
    capped = (await mail_records(session, companies[6]))[0]
    assert (capped["outcome"], capped["inbox_item_id"], capped["attachments"]) == ("fan_out_capped", None, [])

  async def test_keeps_a_rejected_attachment_bad_type_as_a_duplicate_on_redelivery(
    self, session: AsyncSession, company: UUID, user: User, acme: str, resend: Resend
  ) -> None:
    rejected = (
      await session.execute(
        text("""
          INSERT INTO invoice_inbox_items (company_id, user_id, status, source, resend_email_id, resend_attachment_id, raw_email_payload)
          VALUES (:c, :u, 'error', 'email', :e, 'att_1', CAST('{"mime": "application/zip"}' AS jsonb)) RETURNING id
        """),
        {"c": company, "u": user.id, "e": EMAIL_ID},
      )
    ).scalar_one()
    data = body_of(await post(session))["data"]
    assert data["results"] == [{"attachment_id": "att_1", "inbox_item_id": str(rejected), "duplicate": True}]

  async def test_records_a_duplicate_outcome_when_resend_retries_the_webhook(
    self, session: AsyncSession, company: UUID, user: User, acme: str, resend: Resend
  ) -> None:
    filed = (
      await session.execute(
        text(FILED_ROW),
        {"c": company, "u": user.id, "e": EMAIL_ID},
      )
    ).scalar_one()
    await post(session)
    assert (await mail_records(session, company))[0]["attachments"] == [{"id": "att_1", "outcome": "duplicate", "inbox_item_id": str(filed)}]

  async def test_records_a_rejected_outcome_for_an_attachment_type_outside_the_allowlist(
    self, session: AsyncSession, company: UUID, acme: str, resend: Resend
  ) -> None:
    resend.downloads["att_1"] = ResendAttachmentDownload("att_1", "data.zip", "application/zip", b"PK")
    await post(session)
    outcome = (await mail_records(session, company))[0]["attachments"][0]
    rejected_row = (await items(session, company))[0]
    assert outcome == {"id": "att_1", "outcome": "rejected", "reason": "unsupported_type", "mime": "application/zip", "inbox_item_id": str(rejected_row["id"])}

  async def test_keeps_an_attachment_whose_processing_threw_as_an_error_row_and_records_it_as_failed(
    self, session: AsyncSession, company: UUID, acme: str, resend: Resend
  ) -> None:
    resend.downloads["att_1"] = RuntimeError("download timed out")
    data = body_of(await post(session))["data"]
    assert data["results"] == [{"attachment_id": "att_1", "error": "download timed out"}]
    row = (await items(session, company))[0]
    assert row["error_message"] == "Bilagan kunde inte tas emot: download timed out. Skicka den igen."
    assert row["raw_email_payload"]["transient"] is True
    assert (await mail_records(session, company))[0]["attachments"] == [{"id": "att_1", "outcome": "failed", "inbox_item_id": str(row["id"])}]

  async def test_does_not_write_a_second_error_row_when_the_upload_made_its_own_row_before_throwing(
    self, session: AsyncSession, company: UUID, user: User, acme: str, resend: Resend
  ) -> None:
    async def own_row(s: AsyncSession, company_id: str, meta: dict[str, Any]) -> None:
      await s.execute(
        text(OWN_ROW),
        {"c": company_id, "u": user.id, "e": meta["resendEmailId"], "a": meta["resendAttachmentId"]},
      )

    resend.upload_side = own_row
    resend.upload_error = RuntimeError("extraction crashed")
    await post(session)
    rows = await items(session, company)
    assert len(rows) == 1 and rows[0]["status"] == "received"
    assert (await mail_records(session, company))[0]["attachments"][0] == {"id": "att_1", "outcome": "failed", "inbox_item_id": str(rows[0]["id"])}

  async def test_drops_a_mail_still_over_the_minute_cap_past_the_redelivery_window_and_records_it_on_the_mail_record_too(
    self, session: AsyncSession, company: UUID, acme: str, resend: Resend, quota: Quota
  ) -> None:
    # The fixture mail was received in April: far past the redelivery window.
    quota.result = InboxLimitResult(ok=False, retry_after_sec=60, scope="minute")
    response = await post(session)
    assert (response.status_code, body_of(response)["data"]) == (200, {"processed": 0, "reason": "rate_limited"})
    assert len(await mail_records(session, company, "RateLimitedDropped")) == 1
    [record] = await mail_records(session, company)
    assert (record["outcome"], record["attachments"]) == ("rate_limited", [])

  async def test_hands_a_young_mail_over_the_minute_cap_back_to_resend_with_a_429_and_files_or_records_nothing(
    self, session: AsyncSession, company: UUID, acme: str, resend: Resend, quota: Quota
  ) -> None:
    # crm#1783: 42 forwards in 20 seconds, 30 filed, the other 12 dropped with nothing in the Inkorg.
    resend.event = received_event(created_at=just_now())
    quota.result = InboxLimitResult(ok=False, retry_after_sec=60, scope="minute")
    response = await post(session)
    assert (response.status_code, response.headers["Retry-After"]) == (429, "60")
    assert body_of(response)["data"] == {"reason": "rate_limited_redelivery", "retry_after": 60}
    # The delivery that gets through records the mail: this attempt leaves no history event, row or download.
    assert await mail_records(session, company) == [] and await mail_records(session, company, "RateLimitedDropped") == []
    assert (resend.download_calls, resend.uploads, await items(session, company)) == ([], [], [])

  async def test_keeps_dropping_a_young_mail_over_the_day_cap(self, session: AsyncSession, company: UUID, acme: str, resend: Resend, quota: Quota) -> None:
    resend.event = received_event(created_at=just_now())
    quota.result = InboxLimitResult(ok=False, retry_after_sec=3600, scope="day")
    response = await post(session)
    assert (response.status_code, body_of(response)["data"]["reason"]) == (200, "rate_limited")
    assert (await mail_records(session, company))[0]["outcome"] == "rate_limited"


class TestOverlappingRedelivery:
  """Resend retries while the first run is still extracting."""

  async def test_records_an_attachment_the_other_delivery_filed_first_as_a_duplicate_and_files_the_rest(
    self, session: AsyncSession, company: UUID, acme: str, resend: Resend, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    from api.supplier_invoices import inbox_inbound_route

    errors: list[str] = []
    monkeypatch.setattr(inbox_inbound_route.extension_log, "error", lambda message, *_: errors.append(message))
    resend.email = {"html": None, "text": "Body", "attachments": [PDF, {**PDF, "id": "att_2", "filename": "faktura-2.pdf"}]}
    resend.upload_results = [
      {"inbox_item_id": "item-other-delivery", "skip_reason": "duplicate_delivery", "duplicate": True},
      {"inbox_item_id": "item-2", "skip_reason": None},
    ]
    response = await post(session)
    assert response.status_code == 200
    assert body_of(response)["data"]["results"] == [
      {"attachment_id": "att_1", "inbox_item_id": "item-other-delivery", "duplicate": True},
      {"attachment_id": "att_2", "inbox_item_id": "item-2"},
    ]
    assert (await mail_records(session, company))[0]["attachments"] == [
      {"id": "att_1", "outcome": "duplicate", "inbox_item_id": "item-other-delivery"},
      {"id": "att_2", "outcome": "filed", "inbox_item_id": "item-2"},
    ]
    # Already received is not a failure: no error row asking the user to send it again, nothing at error level.
    assert await items(session, company) == []
    assert errors == []

  async def test_does_not_extract_the_parts_of_a_forwarded_eml_again_on_redelivery_and_still_files_a_part_not_yet_filed(
    self, session: AsyncSession, company: UUID, user: User, acme: str, resend: Resend
  ) -> None:
    await session.execute(text(OWN_ROW), {"c": company, "u": user.id, "e": EMAIL_ID, "a": "att_eml#0"})
    [filed] = await items(session, company)
    resend.email = {"html": None, "text": "Fwd", "attachments": [FWD_EML]}
    resend.downloads["att_eml"] = ResendAttachmentDownload(
      "att_eml", "Fakturor.eml", "message/rfc822", mixed_eml(("application/pdf", "faktura-1.pdf"), ("application/pdf", "faktura-2.pdf"))
    )
    data = body_of(await post(session))["data"]
    assert data["results"] == [
      {"attachment_id": "att_eml#0", "inbox_item_id": str(filed["id"]), "duplicate": True},
      {"attachment_id": "att_eml#1", "inbox_item_id": "item-1"},
    ]
    # Only the part not yet filed is uploaded and extracted.
    assert [u["meta"]["resendAttachmentId"] for u in resend.uploads] == ["att_eml#1"]
    assert len(await items(session, company)) == 1
    assert (await mail_records(session, company))[0]["attachments"] == [
      {"id": "att_eml#0", "outcome": "duplicate", "inbox_item_id": str(filed["id"])},
      {"id": "att_eml#1", "outcome": "filed", "inbox_item_id": "item-1"},
    ]

  async def test_files_no_further_body_copy_when_overlapping_deliveries_already_left_two(
    self, session: AsyncSession, company: UUID, user: User, acme: str, resend: Resend
  ) -> None:
    bodies = [str((await session.execute(text(BODY_ROW), {"c": company, "u": user.id, "e": EMAIL_ID})).scalar_one()) for _ in range(2)]
    resend.email = {"html": "<p>Kvitto 119,00 kr</p>", "text": None, "attachments": []}
    data = body_of(await post(session))["data"]
    assert data["reason"] == "email_body_duplicate"
    assert data["inbox_item_id"] in bodies
    assert resend.uploads == []

  async def test_fails_closed_when_the_body_lookup_errors_so_resend_redelivers(
    self, session: AsyncSession, company: UUID, acme: str, resend: Resend, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    from api.supplier_invoices import inbox_inbound_route

    real = inbox_inbound_route.repository.fetch

    async def failing(s: Any, sql: str, params: Any = None) -> Any:
      if "resend_attachment_id IS NULL" in sql:
        return inbox_inbound_route.repository.Fetched(rows=[], error={"message": "connection reset"})
      return await real(s, sql, params)

    monkeypatch.setattr(inbox_inbound_route.repository, "fetch", failing)
    resend.email = {"html": "<p>Kvitto 119,00 kr</p>", "text": None, "attachments": []}
    with pytest.raises(RuntimeError, match="Body dedupe lookup failed: connection reset"):
      await post(session)
    assert resend.uploads == []


TEXT_PART = part("att_txt", None, "text/plain", 400)
INVITE = part("att_ics", "invite.ics", "text/calendar; method=REQUEST")
SMIME = part("att_p7s", "smime.p7s", "application/pkcs7-signature", 4000)


class TestTextPlainPart:
  """crm#1783."""

  async def test_is_ignored_next_to_a_pdf_no_rejection_row_and_the_pdf_is_filed(self, session: AsyncSession, company: UUID, acme: str, resend: Resend) -> None:
    resend.email = {"html": None, "text": "Body", "attachments": [TEXT_PART, PDF]}
    data = body_of(await post(session))["data"]
    assert data["results"] == [{"attachment_id": "att_1", "inbox_item_id": "item-1"}]
    assert resend.download_calls == ["att_1"]
    assert await items(session, company) == []
    assert (await mail_records(session, company))[0]["attachments"] == [
      {"id": "att_txt", "outcome": "ignored", "reason": "text_part", "mime": "text/plain"},
      {"id": "att_1", "outcome": "filed", "inbox_item_id": "item-1"},
    ]

  async def test_keeps_its_rejection_row_when_it_is_the_only_part_of_the_mail(self, session: AsyncSession, company: UUID, acme: str, resend: Resend) -> None:
    resend.email = {"html": None, "text": "Body", "attachments": [TEXT_PART]}
    resend.downloads["att_txt"] = ResendAttachmentDownload("att_txt", "attachment-att_txt", "text/plain", b"Kvitto")
    assert (await post(session)).status_code == 200
    [row] = await items(session, company)
    assert row["error_message"] == "Avvisad: filtypen text/plain stöds inte"
    [outcome] = (await mail_records(session, company))[0]["attachments"]
    assert (outcome["id"], outcome["outcome"], outcome["reason"], outcome["inbox_item_id"]) == ("att_txt", "rejected", "unsupported_type", str(row["id"]))


class TestMailMachineryPart:
  """A calendar invite or mail signature next to a document (crm#1809)."""

  async def test_is_ignored_next_to_a_pdf_no_rejection_row_no_download_and_the_pdf_is_filed(
    self, session: AsyncSession, company: UUID, acme: str, resend: Resend
  ) -> None:
    resend.email = {"html": None, "text": "Body", "attachments": [INVITE, PDF, SMIME]}
    data = body_of(await post(session))["data"]
    assert data["results"] == [{"attachment_id": "att_1", "inbox_item_id": "item-1"}]
    assert resend.download_calls == ["att_1"]
    assert await items(session, company) == []
    # The mail's history still says what became of every part.
    assert (await mail_records(session, company))[0]["attachments"] == [
      {"id": "att_ics", "outcome": "ignored", "reason": "mail_part", "mime": "text/calendar"},
      {"id": "att_1", "outcome": "filed", "inbox_item_id": "item-1"},
      {"id": "att_p7s", "outcome": "ignored", "reason": "mail_part", "mime": "application/pkcs7-signature"},
    ]

  async def test_keeps_the_rejection_row_of_a_type_that_may_be_a_document_next_to_the_same_pdf(
    self, session: AsyncSession, company: UUID, acme: str, resend: Resend
  ) -> None:
    resend.email = {"html": None, "text": "Body", "attachments": [PDF, part("att_tif", "kvitto.tif", "image/tiff", 30_000)]}
    resend.downloads["att_tif"] = ResendAttachmentDownload("att_tif", "kvitto.tif", "image/tiff", b"II")
    assert (await post(session)).status_code == 200
    [row] = await items(session, company)
    assert row["error_message"] == "Avvisad: filtypen image/tiff stöds inte"
    assert (await mail_records(session, company))[0]["attachments"] == [
      {"id": "att_1", "outcome": "filed", "inbox_item_id": "item-1"},
      {"id": "att_tif", "outcome": "rejected", "reason": "unsupported_type", "mime": "image/tiff", "inbox_item_id": str(row["id"])},
    ]

  async def test_is_ignored_among_the_parts_of_a_forwarded_eml_too(self, session: AsyncSession, company: UUID, acme: str, resend: Resend) -> None:
    resend.email = {"html": None, "text": "Fwd", "attachments": [FWD_EML]}
    resend.downloads["att_eml"] = ResendAttachmentDownload(
      "att_eml", "Faktura.eml", "message/rfc822", mixed_eml(("application/pdf", "faktura.pdf"), ("application/pkcs7-signature", "smime.p7s"))
    )
    data = body_of(await post(session))["data"]
    assert data["results"] == [{"attachment_id": "att_eml#0", "inbox_item_id": "item-1"}]
    assert len(resend.uploads) == 1
    assert await items(session, company) == []
    assert (await mail_records(session, company))[0]["attachments"] == [
      {"id": "att_eml#0", "outcome": "filed", "inbox_item_id": "item-1"},
      {"id": "att_eml#1", "outcome": "ignored", "reason": "mail_part", "mime": "application/pkcs7-signature"},
    ]

  async def test_keeps_its_rejection_row_when_no_part_of_the_mail_can_be_a_document(
    self, session: AsyncSession, company: UUID, acme: str, resend: Resend
  ) -> None:
    resend.email = {"html": None, "text": "Body", "attachments": [TEXT_PART, INVITE]}
    resend.downloads["att_ics"] = ResendAttachmentDownload("att_ics", "invite.ics", "text/calendar", b"BEGIN:VCALENDAR")
    assert (await post(session)).status_code == 200
    [row] = await items(session, company)
    assert (row["status"], row["resend_attachment_id"]) == ("error", "att_ics")
    assert (await mail_records(session, company))[0]["attachments"] == [
      {"id": "att_txt", "outcome": "ignored", "reason": "text_part", "mime": "text/plain"},
      {"id": "att_ics", "outcome": "rejected", "reason": "unsupported_type", "mime": "text/calendar", "inbox_item_id": str(row["id"])},
    ]


# ── inbound-history-payloads.test.ts ─────────────────────────────────────────────────────────────────────────────


def _no_pii(payload: dict[str, Any]) -> None:
  flat = json.dumps(payload)
  for forbidden in ("billing@supplier.com", "Invoice #5678", "acme-ab-x7f2", "arcim.io"):
    assert forbidden not in flat


class TestInboundHistoryPayloads:
  async def test_records_rate_limited_dropped_without_the_sender_address_or_the_subject(
    self, session: AsyncSession, company: UUID, acme: str, resend: Resend, quota: Quota
  ) -> None:
    quota.result = InboxLimitResult(ok=False, retry_after_sec=30, scope="minute")
    await post(session)
    record = (await mail_records(session, company, "RateLimitedDropped"))[0]
    assert {k: v for k, v in record.items() if k != "_correlation"} == {"scope": "minute", "retry_after_sec": 30, "attachment_count": 1}
    _no_pii(record)

  async def test_records_attachments_truncated_without_the_sender_address_or_the_subject(
    self, session: AsyncSession, company: UUID, acme: str, resend: Resend
  ) -> None:
    resend.email = {"html": None, "text": "Body", "attachments": [{**PDF, "id": f"att_{i}"} for i in range(22)]}
    await post(session)
    record = (await mail_records(session, company, "AttachmentsTruncated"))[0]
    assert {k: v for k, v in record.items() if k != "_correlation"} == {"total": 22, "processed": 20, "dropped": 2}
    _no_pii(record)

  async def test_records_inbound_mail_received_with_ids_and_a_closed_vocabulary_only(
    self, session: AsyncSession, company: UUID, acme: str, resend: Resend
  ) -> None:
    resend.event = received_event(to=["acme-ab-x7f2+lev@arcim.io"])
    await post(session)
    record = (await mail_records(session, company))[0]
    assert set(record) - {"_correlation"} == {
      "inbox_id", "tags", "unknown_tag_count", "kind_hint", "tag_conflict", "outcome", "attachment_count", "inbox_item_id", "attachments",
    }  # fmt: skip
    assert (record["inbox_id"], record["outcome"]) == (acme, "attachments")
    _no_pii(record)

  async def test_records_a_file_the_company_already_had_as_a_duplicate_not_as_filed(
    self, session: AsyncSession, company: UUID, acme: str, resend: Resend
  ) -> None:
    # PH 225: the first attachment joins the item an earlier mail filed (its bytes were archived already).
    resend.email = {"html": None, "text": "Body", "attachments": [{**PDF, "id": "att_0"}, PDF]}
    resend.upload_results = [
      {"inbox_item_id": "item-earlier", "skip_reason": "duplicate_content", "duplicate": True},
      {"inbox_item_id": "item-new", "skip_reason": None},
    ]
    response = await post(session)
    assert response.status_code == 200
    assert body_of(response)["data"]["results"] == [
      {"attachment_id": "att_0", "inbox_item_id": "item-earlier", "duplicate": True},
      {"attachment_id": "att_1", "inbox_item_id": "item-new"},
    ]
    assert (await mail_records(session, company))[0]["attachments"] == [
      {"id": "att_0", "outcome": "duplicate", "inbox_item_id": "item-earlier", "reason": "duplicate_content"},
      {"id": "att_1", "outcome": "filed", "inbox_item_id": "item-new"},
    ]

  async def test_keeps_the_mail_traceable_through_the_resend_email_id(self, session: AsyncSession, company: UUID, acme: str, resend: Resend) -> None:
    await post(session)
    assert (await mail_records(session, company))[0]["_correlation"] == EMAIL_ID


def _nested_related_eml(text_body: str, image: bytes) -> bytes:
  """mixed > alternative > (plain, related > (html, inline png with a Content-ID)), as Apple Mail and Gmail send it."""
  inner = EmailMessage()
  inner["From"] = "kvitto@butik.se"
  inner["To"] = "jag@example.se"
  inner["Subject"] = "Ditt kvitto"
  inner["Message-ID"] = "<inner@butik.se>"
  inner.set_content(text_body)
  inner.add_alternative(f"<p>{text_body}</p><img src='cid:logo@butik'>", subtype="html")
  html_part = inner.get_payload()[1]
  assert isinstance(html_part, EmailMessage)
  html_part.add_related(image, maintype="image", subtype="png", cid="<logo@butik>")
  inner.make_mixed()
  return inner.as_bytes()


class TestForwardedEmlParts:
  """mailparser lists every non-body leaf as an attachment, nested inline images included."""

  async def test_lists_an_inline_image_nested_in_related_under_alternative(self) -> None:
    parsed = parse_eml(_nested_related_eml("Skickat från min iPhone", b"\x89PNG" + b"0" * 100))
    assert [(a["contentType"], a["contentId"], a["size"]) for a in parsed["attachments"]] == [("image/png", "<logo@butik>", 104)]
    assert parsed["text"].strip() == "Skickat från min iPhone"
    assert "Skickat från min iPhone" in parsed["html"]

  async def test_keeps_the_guard_for_a_forwarded_note_whose_only_part_is_a_nested_signature_image(
    self, session: AsyncSession, company: UUID, acme: str, resend: Resend
  ) -> None:
    resend.email = {"html": None, "text": "Fwd", "attachments": [FWD_EML]}
    raw = _nested_related_eml("Skickat från min iPhone", b"\x89PNG" + b"0" * 100)
    resend.downloads["att_eml"] = ResendAttachmentDownload("att_eml", "fwd.eml", "message/rfc822", raw)
    data = body_of(await post(session))["data"]
    assert data["results"] == [{"attachment_id": "att_eml", "error": "eml_no_inner_attachments"}]
    assert resend.uploads == []
    outcomes = (await mail_records(session, company))[0]["attachments"]
    assert [(o["id"], o["outcome"]) for o in outcomes] == [("att_eml#0", "ignored"), ("att_eml", "rejected")]

  async def test_files_a_nested_inline_receipt_photo_too_large_to_be_a_signature(self, session: AsyncSession, company: UUID, acme: str, resend: Resend) -> None:
    resend.email = {"html": None, "text": "Fwd", "attachments": [FWD_EML]}
    raw = _nested_related_eml("Se bild", b"\x89PNG" + b"0" * 70_000)
    resend.downloads["att_eml"] = ResendAttachmentDownload("att_eml", "fwd.eml", "message/rfc822", raw)
    data = body_of(await post(session))["data"]
    assert data["results"] == [{"attachment_id": "att_eml#0", "inbox_item_id": "item-1"}]
    assert resend.uploads[0]["file"]["type"] == "image/png"

  async def test_does_not_skip_a_zero_byte_inner_attachment(self, session: AsyncSession, company: UUID, acme: str, resend: Resend) -> None:
    inner = EmailMessage()
    inner["Subject"] = "Faktura"
    inner.set_content("Se bifogad faktura.")
    inner.add_attachment(b"", maintype="application", subtype="pdf", filename="faktura.pdf")
    resend.email = {"html": None, "text": "Fwd", "attachments": [FWD_EML]}
    resend.downloads["att_eml"] = ResendAttachmentDownload("att_eml", "fwd.eml", "message/rfc822", inner.as_bytes())
    data = body_of(await post(session))["data"]
    assert data["results"] == [{"attachment_id": "att_eml#0", "inbox_item_id": "item-1"}]
    assert (resend.uploads[0]["file"]["name"], resend.uploads[0]["file"]["buffer"]) == ("faktura.pdf", b"")

  async def test_files_an_octet_stream_attachment_typed_by_its_name_and_keeps_a_trailing_text_part_in_the_body(
    self, session: AsyncSession, company: UUID, acme: str, resend: Resend
  ) -> None:
    # mailparser types an application/octet-stream attachment from its file name, and a text/plain part without an
    # attachment disposition is body wherever it sits, so the signature after the file is no attachment.
    raw = (
      b"From: Spotify <no-reply@spotify.com>\r\nSubject: Faktura\r\nMIME-Version: 1.0\r\nContent-Type: multipart/mixed; boundary=XX\r\n\r\n"
      + b"--XX\r\nContent-Type: text/plain\r\n\r\nHej, se bifogat.\r\n"
      + b"--XX\r\nContent-Type: application/octet-stream; name=faktura.pdf\r\nContent-Disposition: attachment; filename=faktura.pdf\r\n"
      + b"Content-Transfer-Encoding: base64\r\n\r\nJVBERi0xLjQK\r\n"
      + b"--XX\r\nContent-Type: text/plain\r\n\r\n-- signatur\r\n--XX--\r\n"
    )
    parsed = parse_eml(raw)
    assert parsed["text"] == "Hej, se bifogat.\n-- signatur"
    resend.email = {"html": None, "text": "Fwd", "attachments": [FWD_EML]}
    resend.downloads["att_eml"] = ResendAttachmentDownload("att_eml", "fwd.eml", "message/rfc822", raw)
    data = body_of(await post(session))["data"]
    assert data["results"] == [{"attachment_id": "att_eml#0", "inbox_item_id": "item-1"}]
    assert (resend.uploads[0]["file"]["type"], resend.uploads[0]["file"]["name"]) == ("application/pdf", "faktura.pdf")
    assert resend.uploads[0]["meta"]["from"] == '"Spotify" <no-reply@spotify.com>'
    assert await items(session, company) == []
    outcomes = (await mail_records(session, company))[0]["attachments"]
    assert outcomes == [{"id": "att_eml#0", "outcome": "filed", "inbox_item_id": "item-1"}]

  async def test_embeds_the_text_mailparser_derives_from_an_html_only_forwarded_receipt(
    self, session: AsyncSession, company: UUID, acme: str, resend: Resend
  ) -> None:
    import pypdfium2 as pdfium

    raw = (
      b"From: Butik <kvitto@butik.se>\r\nSubject: Ditt kvitto\r\nContent-Type: text/html; charset=utf-8\r\n\r\n"
      + b"<h2>Kvitto</h2>\r\n<p>Summa 125,00 kr<br>Moms 25,00 kr</p>\r\n<p>"
      + RECEIPT_TEXT.encode()
      + b"</p>\r\n"
    )
    resend.email = {"html": None, "text": "Fwd", "attachments": [FWD_EML]}
    resend.downloads["att_eml"] = ResendAttachmentDownload("att_eml", "fwd.eml", "message/rfc822", raw)
    data = body_of(await post(session))["data"]
    assert data["results"] == [{"attachment_id": "att_eml", "inbox_item_id": "item-1"}]
    pdf = pdfium.PdfDocument(resend.uploads[0]["file"]["buffer"])
    embedded = {pdf.get_attachment(i).get_name(): bytes(pdf.get_attachment(i).get_data()) for i in range(pdf.count_attachments())}
    assert embedded["original.html"].startswith(b"<h2>Kvitto</h2>\n<p>Summa")
    assert b"\r" not in embedded["original.html"]
    assert embedded["original.txt"].decode().startswith("KVITTO\n\nSumma 125,00 kr\nMoms 25,00 kr\n\nTack för ditt köp")


class TestSanitiseFilename:
  async def test_takes_the_basename_as_node_does_trailing_separators_stripped(self) -> None:
    assert pipeline.sanitise_filename("x.pdf/", "unknown") == "x.pdf"
    assert pipeline.sanitise_filename("dir/a.pdf//", "unknown") == "a.pdf"
    assert pipeline.sanitise_filename("/", "unknown") == "unknown"


class TestEmailBodyUnderlagMetadata:
  async def test_carries_the_document_metadata_with_the_message_id_as_keywords(self) -> None:
    import pypdfium2 as pdfium
    from api.supplier_invoices.email_body_underlag import render_email_body_underlag

    doc = await render_email_body_underlag(
      {
        "from": "kvitto@butik.se",
        "to": "jag@example.se",
        "subject": "Ditt kvitto",
        "receivedAt": "2026-01-02T10:00:00.000Z",
        "messageId": "<abc123@butik.se>",
        "html": None,
        "text": RECEIPT_TEXT,
      },
      generated_at="2026-01-02",
    )
    assert doc is not None
    meta = pdfium.PdfDocument(doc["buffer"]).get_metadata_dict()
    assert (meta["Title"], meta["Subject"], meta["Keywords"], meta["Creator"]) == (
      "Ditt kvitto",
      "E-postmeddelande sparat som underlag",
      "<abc123@butik.se>",
      "Fortknox",
    )
