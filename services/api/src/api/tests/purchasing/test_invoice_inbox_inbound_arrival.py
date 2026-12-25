"""Port of inbound-arrival.test.ts (10 cases, src/extensions/general/invoice-inbox/__tests__): an inbound mail recorded
as an arrival, per company it reached, with its .eml and what it produced.

Only Resend's raw download is faked (an httpx transport); the arrivals, their outputs and the inbox items are real rows
and the .eml lands in the test's own documents bucket. The Resend calls and uploadAndExtract of the two webhook cases
are the webhook suite's.
"""

import json
from typing import Any
from uuid import UUID, uuid4

import httpx
import pytest
from api.bookkeeping import service as bookkeeping
from api.models.user import User
from api.supplier_invoices import inbound_arrival
from api.supplier_invoices.inbound_arrival import InboundMailTargetOutcome, record_inbound_mail_arrivals, trim_email_headers
from api.tests.banking.conftest import insert_document, insert_inbox_item
from api.tests.purchasing.inbox_harness import body_of, quota
from api.tests.purchasing.test_invoice_inbox_inbound_webhook import EMAIL_ID, Resend, acme, other_company, post, received_event, resend
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio

__all__ = ["acme", "quota", "resend"]

RAW = b"From: billing@supplier.example\r\nSubject: Invoice\r\n\r\nSee attached."
RAW_URL = "https://inbound.resend.example/raw/em_123"

EVENT = {
  "email_id": EMAIL_ID,
  "from": "billing@supplier.example",
  "to": ["acme-ab-x7f2@arcim.io"],
  "subject": "Invoice #5678",
  "message_id": "<msg@supplier.example>",
  "created_at": "2026-10-15T09:00:00Z",
}


def received_email(**over: Any) -> dict[str, Any]:
  return {
    "object": "email",
    "id": "em_123",
    "to": ["acme-ab-x7f2@arcim.io"],
    "from": "billing@supplier.example",
    "created_at": "2026-10-15T09:00:00Z",
    "subject": "Invoice #5678",
    "bcc": None,
    "cc": ["bokforing@acme.example"],
    "reply_to": ["ar@supplier.example"],
    "received_for": ["acme-ab-x7f2@arcim.io"],
    "html": "<p>See attached.</p>",
    "text": "See attached.",
    "headers": {
      "Message-ID": "<msg@supplier.example>",
      "DKIM-Signature": "v=1; a=rsa-sha256; b=" + "x" * 500,
      "Date": "Wed, 15 Oct 2026 09:00:00 +0000",
    },
    "message_id": "<msg@supplier.example>",
    "raw": {"download_url": RAW_URL, "expires_at": "2026-10-15T10:00:00Z"},
    "attachments": [
      {"id": "att_1", "filename": "invoice.pdf", "size": 1234, "content_type": "application/pdf", "content_id": None, "content_disposition": "attachment"}
    ],
    **over,
  }


class RawDownload:
  """Resend's raw download: the URLs asked for, and the answer."""

  def __init__(self, monkeypatch: pytest.MonkeyPatch) -> None:
    self.calls: list[str] = []
    self.answer = httpx.Response(200, content=RAW)

    def handle(request: httpx.Request) -> httpx.Response:
      self.calls.append(str(request.url))
      return httpx.Response(self.answer.status_code, content=self.answer.content)

    monkeypatch.setattr(inbound_arrival, "_http_client", lambda: httpx.AsyncClient(transport=httpx.MockTransport(handle)))


@pytest.fixture
def raw(monkeypatch: pytest.MonkeyPatch) -> RawDownload:
  return RawDownload(monkeypatch)


class Filed:
  """What the webhook filed for one company: a body underlag, an attachment and a rejection row without a document."""

  def __init__(self, company: UUID) -> None:
    self.company = str(company)
    self.inbox = str(uuid4())
    self.doc_body = self.doc_att = self.item_body = self.item_att = self.item_rejected = ""

  def target(self, **over: Any) -> InboundMailTargetOutcome:
    return {  # type: ignore[return-value]
      "company_id": self.company,
      "inbox_id": self.inbox,
      "tags": ["lev"],
      "attachments": [
        {"id": "att_1", "outcome": "filed", "inbox_item_id": self.item_att},
        {"id": "att_2", "outcome": "rejected", "inbox_item_id": self.item_rejected},
        {"id": "att_3", "outcome": "ignored"},
      ],
      **over,
    }


async def filed(session: AsyncSession, company: UUID, user_id: UUID) -> Filed:
  f = Filed(company)
  doc_body, doc_att = await insert_document(session, company, user_id), await insert_document(session, company, user_id)
  f.doc_body, f.doc_att = str(doc_body), str(doc_att)
  f.item_body = str(await insert_inbox_item(session, company, user_id, document_id=doc_body))
  f.item_att = str(await insert_inbox_item(session, company, user_id, document_id=doc_att))
  f.item_rejected = str(await insert_inbox_item(session, company, user_id, status="error"))
  return f


async def arrivals(session: AsyncSession) -> list[dict[str, Any]]:
  return [dict(r) for r in (await session.execute(text("SELECT * FROM arrivals ORDER BY created_at, original_path"))).mappings()]


async def outputs(session: AsyncSession) -> list[tuple[str, str, str]]:
  rows = await session.execute(text("SELECT output_kind, output_id, role FROM arrival_outputs ORDER BY position, output_kind"))
  return [(r[0], str(r[1]), r[2]) for r in rows]


class TestRecordInboundMailArrivals:
  async def test_records_the_mail_with_its_sender_text_and_trimmed_headers_keeps_the_whole_eml_and_links_what_it_produced(
    self, session: AsyncSession, company: UUID, user: User, raw: RawDownload
  ) -> None:
    f = await filed(session, company, user.id)
    await record_inbound_mail_arrivals(session, email=received_email(), event=EVENT, targets=[f.target()])
    assert raw.calls == [RAW_URL]
    [row] = await arrivals(session)
    assert row["received_at"].isoformat() == "2026-10-15T09:00:00+00:00"
    assert {k: row[k] for k in ("company_id", "source", "source_ref", "sender", "subject", "message_text", "original_mime", "original_size", "fetched_by")} == {
      "company_id": company,
      "source": "intake_email",
      "source_ref": EMAIL_ID,
      "sender": {
        "from": "billing@supplier.example",
        "to": ["acme-ab-x7f2@arcim.io"],
        "cc": ["bokforing@acme.example"],
        "reply_to": ["ar@supplier.example"],
      },
      "subject": "Invoice #5678",
      "message_text": "See attached.",
      "original_mime": "message/rfc822",
      "original_size": len(RAW),
      "fetched_by": {"type": "webhook", "label": "resend-inbound"},
    }
    assert row["original_path"] == f"documents/{company}/arrivals/{row['id']}/em_123.eml"
    assert row["source_meta"] == {
      "headers": {"message-id": "<msg@supplier.example>", "date": "Wed, 15 Oct 2026 09:00:00 +0000"},
      "message_id": "<msg@supplier.example>",
      "inbox_id": f.inbox,
      "tags": ["lev"],
      "has_html": True,
      "attachments": [{"id": "att_1", "filename": "invoice.pdf", "content_type": "application/pdf", "size": 1234}],
    }
    # The object is there: a second write to the same key is refused.
    assert await bookkeeping.upload_documents_bucket_object(row["original_path"], b"x", "message/rfc822", upsert=False) is not None
    assert await outputs(session) == [
      ("document", f.doc_att, "attachment"),
      ("inbox_item", f.item_att, "attachment"),
      ("inbox_item", f.item_rejected, "attachment"),
    ]

  async def test_links_the_body_underlag_with_role_body(self, session: AsyncSession, company: UUID, user: User, raw: RawDownload) -> None:
    f = await filed(session, company, user.id)
    target = f.target(reason="email_body", inbox_item_id=f.item_body, attachments=[])
    await record_inbound_mail_arrivals(session, email=received_email(attachments=[]), event=EVENT, targets=[target])
    assert await outputs(session) == [("document", f.doc_body, "body"), ("inbox_item", f.item_body, "body")]

  async def test_downloads_the_mail_once_for_two_companies_and_stores_a_copy_in_each(
    self, session: AsyncSession, company: UUID, user: User, raw: RawDownload
  ) -> None:
    second, owner = await other_company(session, "beta-ab-1111")
    targets = [(await filed(session, company, user.id)).target(), (await filed(session, second, owner)).target()]
    await record_inbound_mail_arrivals(session, email=received_email(), event=EVENT, targets=targets)
    assert len(raw.calls) == 1
    rows = {r["company_id"]: r for r in await arrivals(session)}
    assert set(rows) == {company, second}
    for owner_company, row in rows.items():
      assert row["original_path"].startswith(f"documents/{owner_company}/arrivals/")
      assert row["original_size"] == len(RAW)

  async def test_on_a_redelivery_neither_downloads_nor_stores_again_and_the_links_stay_idempotent(
    self, session: AsyncSession, company: UUID, user: User, raw: RawDownload
  ) -> None:
    f = await filed(session, company, user.id)
    await record_inbound_mail_arrivals(session, email=received_email(), event=EVENT, targets=[f.target()])
    [before] = await arrivals(session)
    raw.calls.clear()
    await record_inbound_mail_arrivals(session, email=received_email(), event=EVENT, targets=[f.target()])
    assert raw.calls == []
    assert await arrivals(session) == [before]
    assert len(await outputs(session)) == 3

  async def test_skips_a_rate_limited_drop_nothing_entered(self, session: AsyncSession, company: UUID, raw: RawDownload) -> None:
    target = Filed(company).target(reason="rate_limited", attachments=[])
    await record_inbound_mail_arrivals(session, email=received_email(), event=EVENT, targets=[target])
    assert await arrivals(session) == []
    assert raw.calls == []

  async def test_records_the_arrival_without_its_original_when_resend_offers_none_or_the_download_fails(
    self, session: AsyncSession, company: UUID, user: User, raw: RawDownload
  ) -> None:
    f = await filed(session, company, user.id)
    await record_inbound_mail_arrivals(session, email=received_email(raw=None), event=EVENT, targets=[f.target()])
    assert raw.calls == []
    [row] = await arrivals(session)
    assert (row["original_path"], row["source_meta"]["original_missing"]) == (None, "no_raw_from_provider")

    raw.answer = httpx.Response(410, content=b"gone")
    await record_inbound_mail_arrivals(session, email=received_email(), event={**EVENT, "email_id": str(uuid4())}, targets=[f.target()])
    failed = next(r for r in await arrivals(session) if r["id"] != row["id"])
    assert (failed["original_path"], failed["source_meta"]["original_missing"]) == (None, "fetch_failed")

  async def test_never_raises_when_the_database_fails(self, session: AsyncSession, company: UUID, raw: RawDownload) -> None:
    await session.execute(text("ALTER TABLE arrivals RENAME TO arrivals_gone"))
    try:
      await record_inbound_mail_arrivals(session, email=received_email(), event=EVENT, targets=[Filed(company).target()])
    finally:
      await session.execute(text("ALTER TABLE arrivals_gone RENAME TO arrivals"))
    assert await arrivals(session) == []

  async def test_a_message_over_the_cap_is_not_kept(
    self, session: AsyncSession, company: UUID, user: User, raw: RawDownload, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    """Python-only."""
    monkeypatch.setattr(inbound_arrival, "MAX_RAW_EMAIL_BYTES", len(RAW) - 1)
    f = await filed(session, company, user.id)
    await record_inbound_mail_arrivals(session, email=received_email(), event=EVENT, targets=[f.target()])
    [row] = await arrivals(session)
    assert (row["original_path"], row["source_meta"]["original_missing"]) == (None, "fetch_failed")


class TestTrimEmailHeaders:
  async def test_drops_transport_signatures_lowercases_names_and_caps_values(self) -> None:
    trimmed = trim_email_headers({"Subject": "s" * 2_000, "ARC-Seal": "x", "X-MS-Exchange-Organization-AuthAs": "Anonymous", "In-Reply-To": "<a@b>"})
    assert list(trimmed) == ["subject", "in-reply-to"]
    assert len(trimmed["subject"]) == 1_000
    assert trim_email_headers(None) == {}


class TestPostInboundRecordsTheArrival:
  async def test_files_the_attachment_as_before_and_records_the_mail_as_an_arrival_linked_to_it(
    self, session: AsyncSession, company: UUID, user: User, acme: str, resend: Resend, raw: RawDownload
  ) -> None:
    f = await filed(session, company, user.id)
    resend.event = received_event(created_at=EVENT["created_at"])
    resend.email = received_email()
    resend.upload_results = [{"document_id": f.doc_att, "inbox_item_id": f.item_att}]
    response = await post(session)
    assert response.status_code == 200
    data = body_of(response)["data"]
    assert (data["processed"], data["results"]) == (1, [{"attachment_id": "att_1", "inbox_item_id": f.item_att}])
    [row] = await arrivals(session)
    assert (row["company_id"], row["source"], row["source_ref"], row["original_mime"]) == (company, "intake_email", EMAIL_ID, "message/rfc822")
    assert row["source_meta"]["inbox_id"] == acme
    assert await outputs(session) == [("document", f.doc_att, "attachment"), ("inbox_item", f.item_att, "attachment")]

  async def test_answers_the_same_when_recording_the_arrival_fails(
    self, session: AsyncSession, company: UUID, user: User, acme: str, resend: Resend, raw: RawDownload
  ) -> None:
    f = await filed(session, company, user.id)
    resend.event = received_event(created_at=EVENT["created_at"])
    resend.email = received_email(attachments=[])
    resend.upload_results = [{"document_id": f.doc_body, "inbox_item_id": f.item_body}]
    await session.execute(text("ALTER TABLE arrivals RENAME TO arrivals_gone"))
    try:
      response = await post(session)
    finally:
      await session.execute(text("ALTER TABLE arrivals_gone RENAME TO arrivals"))
    assert response.status_code == 200
    assert json.loads(bytes(response.body)) == {"data": {"processed": 1, "reason": "email_body", "inbox_item_id": f.item_body}}
