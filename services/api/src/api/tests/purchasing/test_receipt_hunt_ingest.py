"""Port of src/lib/receipt-hunt/__tests__/ingest.test.ts (19) and ingest-arrival.test.ts (3): filing a hunted receipt. What must NOT happen: a duplicate
ingest, an oversized download, or one unreadable attachment costing the rest of the run.

The TS mocked uploadDocument, appendProcessingHistory, matchSupplierId and the mail-search service, and answered the
inbox and document reads from a queue. Here those four are faked the same way (`Door`), while the inbox items and the
documents are rows: the upload fake answers a real document_attachments row carrying the extraction that ran on
upload, an "already ingested" message is a mail_hunt item with its file key, and the lost race is a real 23505 on the
partial unique index (the competing row lands after the pre-check).
"""

import json
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any
from uuid import UUID, uuid4

import pytest
from api.bookkeeping import document_service
from api.expenses.receipt_hunt import ingest
from api.expenses.receipt_hunt.ingest import ingest_mail_candidate, sniff_mime_type
from api.mail import service as mail
from api.models.user import User
from api.tests.banking.conftest import insert_document, insert_inbox_item
from api.tests.purchasing.si_fakes import insert_supplier
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio

PDF = {"filename": "kvitto.pdf", "mimeType": "application/pdf", "bytes": b"%PDF-1.4 fake"}


@dataclass
class Door:
  session: AsyncSession
  company: UUID
  user: User
  # What the extraction on upload left on the document row.
  extracted: Any = field(default_factory=lambda: {"total_amount": 425})
  # uploadDocument's answer: None (a fresh document), an exception, or {"deduplicated": True} for a content match.
  upload_answer: Any = None
  upload_calls: list[tuple[Any, ...]] = field(default_factory=list)
  document_id: str | None = None
  # fetchAttachment's answers in order (exceptions raised); PDF once they run out.
  fetch_answers: list[Any] = field(default_factory=list)
  fetch_calls: list[tuple[Any, ...]] = field(default_factory=list)
  history: list[Any] = field(default_factory=list)
  history_failures: int = 0
  supplier_answer: str | None = None
  supplier_calls: list[tuple[Any, ...]] = field(default_factory=list)
  before_insert: Any = None

  async def new_document(self) -> str:
    document = await insert_document(self.session, self.company, self.user.id)
    await self.session.execute(
      text("UPDATE document_attachments SET extracted_data = CAST(:d AS jsonb) WHERE id = :id"),
      {"d": json.dumps(self.extracted) if self.extracted is not None else None, "id": document},
    )
    return str(document)

  async def mail_hunt_items(self) -> list[dict[str, Any]]:
    result = await self.session.execute(
      text("SELECT * FROM invoice_inbox_items WHERE company_id = :c AND source = 'mail_hunt' ORDER BY created_at"), {"c": self.company}
    )
    return [dict(r) for r in result.mappings()]

  async def ingest(self, **overrides: Any) -> Any:
    return await ingest_mail_candidate(self.session, str(self.company), str(self.user.id), candidate(**overrides))


def candidate(**overrides: Any) -> dict[str, Any]:
  return {
    "connectionId": "conn-1",
    "mailbox": "ekonomi@nordvik.se",
    "provider": "gmail",
    "messageId": "msg-1",
    "subject": "Ditt kvitto",
    "from": "no-reply@circlek.se",
    "receivedAt": "2026-05-02T10:00:00Z",
    "attachmentIds": ["att-1"],
    "bodyIsReceipt": False,
    **overrides,
  }


@pytest.fixture
def door(monkeypatch: pytest.MonkeyPatch, session: AsyncSession, company: UUID, user: User) -> Door:
  d = Door(session, company, user)

  async def upload(*args: Any) -> Any:
    d.upload_calls.append(args)
    if isinstance(d.upload_answer, BaseException):
      raise d.upload_answer
    if d.before_insert is not None:
      await d.before_insert()
    document_id = d.document_id or await d.new_document()
    d.document_id = document_id
    return {"id": document_id, "mime_type": "application/pdf", **(d.upload_answer or {})}

  async def fetch(*args: Any) -> Any:
    d.fetch_calls.append(args)
    answer = d.fetch_answers.pop(0) if d.fetch_answers else PDF
    if isinstance(answer, BaseException):
      raise answer
    return answer

  async def append(session: Any, event: Any) -> None:
    if d.history_failures:
      d.history_failures -= 1
      raise RuntimeError("history down")
    d.history.append(event)

  async def match(*args: Any) -> str | None:
    d.supplier_calls.append(args)
    return d.supplier_answer

  monkeypatch.setattr(document_service, "upload_document", upload)
  monkeypatch.setattr(mail, "fetch_mail_attachment", fetch)
  monkeypatch.setattr(ingest, "append_processing_history_with_session", append)
  monkeypatch.setattr(ingest, "match_supplier_id", match)
  return d


async def deduplicated_original(d: Door, *, with_inbox_item: bool) -> tuple[str, UUID | None]:
  """uploadDocument answers a content match against an archived document (doc-orig), optionally already in the inbox."""
  original = await d.new_document()
  d.document_id = original
  d.upload_answer = {"deduplicated": True}
  item = await insert_inbox_item(d.session, d.company, d.user.id, document_id=UUID(original)) if with_inbox_item else None
  return original, item


class TestIngestMailCandidate:
  async def test_files_an_attachment_and_returns_the_pairing_material(self, door: Door) -> None:
    result = await door.ingest()

    assert result is not None
    [row] = await door.mail_hunt_items()
    assert (result["documentId"], result["inboxItemId"], result["fileName"]) == (door.document_id, str(row["id"]), "kvitto.pdf")
    # The download is scoped to the company that is hunting.
    assert door.fetch_calls == [(str(door.company), "conn-1", "msg-1", "att-1")]
    assert row["source"] == "mail_hunt"
    # Provenance goes in channel_context, never extracted_data (a re-extraction overwrites extracted_data wholesale).
    ctx = row["channel_context"]
    assert ctx["mail_message_id"] == "msg-1"
    assert ctx["mail_mailbox"] == "ekonomi@nordvik.se"
    # Keyed per attachment: a batch forward carries receipts for several purchases.
    assert ctx["mail_file_key"] == "msg-1::att-1"
    assert "mail_message_id" not in row["extracted_data"]
    # The extraction that ran on upload is copied onto the inbox item: the pool is read from here.
    assert row["extracted_data"] == {"total_amount": 425}

  async def test_does_not_fetch_anything_for_a_message_already_ingested(self, door: Door) -> None:
    await insert_inbox_item(door.session, door.company, door.user.id, source="mail_hunt", channel_context=json.dumps({"mail_file_key": "msg-1::att-1"}))

    assert await door.ingest() is None
    # The point of the pre-check is that a known message costs no provider call.
    assert door.fetch_calls == []

  async def test_treats_a_unique_violation_as_success_not_an_error(self, door: Door) -> None:
    # Another run won the race; the receipt is filed either way.
    async def rival() -> None:
      await insert_inbox_item(door.session, door.company, door.user.id, source="mail_hunt", channel_context=json.dumps({"mail_file_key": "msg-1::att-1"}))

    door.before_insert = rival
    assert await door.ingest() is None
    assert len(await door.mail_hunt_items()) == 1

  async def test_skips_filing_when_the_archived_duplicate_already_has_an_inbox_item(self, door: Door) -> None:
    original, item = await deduplicated_original(door, with_inbox_item=True)

    assert await door.ingest() is None
    assert await door.mail_hunt_items() == []
    # Locks the flag itself: without dedupeByContent production would silently archive copies again.
    [args] = door.upload_calls
    assert (args[1], args[2], args[4]) == (str(door.user.id), str(door.company), {"upload_source": "mail_hunt", "dedupeByContent": True})
    # The skip is behandlingshistorik, and the payload stays pseudonymous (never a mailbox address).
    [event] = door.history
    assert event.event_type == "DocumentDuplicateSkipped"
    assert event.aggregate_id == original
    expected = {"channel": "mail_hunt", "document_id": original, "inbox_item_id": str(item), "reason": "duplicate_content"}
    assert {k: event.payload[k] for k in expected} == expected
    assert "@" not in json.dumps(event.payload)

  async def test_still_skips_the_duplicate_when_the_history_append_fails(self, door: Door) -> None:
    await deduplicated_original(door, with_inbox_item=True)
    door.history_failures = 1

    assert await door.ingest() is None
    assert await door.mail_hunt_items() == []

  async def test_files_an_item_against_the_existing_document_when_the_duplicate_never_passed_the_inbox(self, door: Door) -> None:
    # A content match against a document with no inbox item must not swallow the receipt (BFL 5 kap).
    original, _ = await deduplicated_original(door, with_inbox_item=False)

    result = await door.ingest()

    [row] = await door.mail_hunt_items()
    assert result is not None
    assert (result["documentId"], result["inboxItemId"]) == (original, str(row["id"]))
    assert str(row["document_id"]) == original

  async def test_ignores_a_body_only_receipt_which_has_nothing_to_download(self, door: Door) -> None:
    assert await door.ingest(attachmentIds=[], bodyIsReceipt=True) is None
    assert door.fetch_calls == []

  async def test_skips_an_oversized_attachment_rather_than_storing_a_report(self, door: Door) -> None:
    door.fetch_answers = [{"filename": "arsredovisning.pdf", "mimeType": "application/pdf", "bytes": bytes(11 * 1024 * 1024)}]

    assert await door.ingest() is None
    assert await door.mail_hunt_items() == []

  async def test_tries_the_next_attachment_when_one_cannot_be_fetched(self, door: Door) -> None:
    door.fetch_answers = [RuntimeError("gmail 404"), PDF]

    result = await door.ingest(attachmentIds=["bad", "good"])

    assert result is not None
    assert result["documentId"] == door.document_id

  async def test_never_throws_when_the_upload_itself_is_rejected(self, door: Door) -> None:
    # Magic-byte validation rejects a mislabelled file; one bad message must not abort a night's hunt.
    door.upload_answer = RuntimeError("File content does not match")
    assert await door.ingest() is None


class TestIngestMailCandidateLikeEveryOtherDoor:
  """The same supplier match, the same "no reading" flag, the same behandlingshistorik entry and upload options."""

  async def test_records_the_arrival_in_behandlingshistorik_pseudonymously(self, door: Door) -> None:
    await door.ingest()

    [row] = await door.mail_hunt_items()
    [event] = door.history
    assert event.event_type == "DocumentIngested"
    assert event.aggregate_id == door.document_id
    assert event.actor == {"type": "system", "id": "receipt-hunt"}
    expected = {"channel": "mail_hunt", "document_id": door.document_id, "inbox_item_id": str(row["id"]), "mime_type": "application/pdf"}
    assert {k: event.payload[k] for k in expected} == expected
    # Never the mailbox address: the payload contract is ids only.
    assert "@" not in json.dumps(event.payload)

  async def test_keeps_the_receipt_filed_when_the_history_append_fails(self, door: Door) -> None:
    door.history_failures = 1

    result = await door.ingest()

    [row] = await door.mail_hunt_items()
    assert result is not None
    assert result["inboxItemId"] == str(row["id"])

  async def test_links_the_supplier_the_reading_names_as_an_upload_would_be(self, door: Door) -> None:
    door.supplier_answer = await insert_supplier(door.session, door.company, door.user.id, supplier_id=str(uuid4()), name="Circle K Sverige AB")
    door.extracted = {"supplier": {"name": "Circle K Sverige AB", "orgNumber": "5560000000"}, "totals": {"total": 425}}

    await door.ingest()

    [(session, company_id, identity)] = door.supplier_calls
    assert session is door.session
    assert company_id == str(door.company)
    assert (identity.name, identity.org_number) == ("Circle K Sverige AB", "5560000000")
    [row] = await door.mail_hunt_items()
    assert str(row["matched_supplier_id"]) == door.supplier_answer
    assert row["extraction_skipped"] is False

  async def test_flags_an_item_whose_document_was_never_read_instead_of_filing_it_as_read(self, door: Door) -> None:
    door.extracted = None

    await door.ingest()

    [row] = await door.mail_hunt_items()
    assert row["extracted_data"] is None
    assert row["extraction_skipped"] is True
    assert row["matched_supplier_id"] is None
    assert door.supplier_calls == []


class TestSniffMimeType:
  """Gmail declared a PDF as application/octet-stream, and uploadDocument validates content against the declared type."""

  async def test_believes_the_bytes_over_a_mail_that_says_octet_stream(self) -> None:
    assert sniff_mime_type(b"%PDF-1.4 ...", "application/octet-stream", "kvitto.pdf") == "application/pdf"

  async def test_recognises_a_photographed_receipt(self) -> None:
    jpeg = bytes([0xFF, 0xD8, 0xFF, 0xE0, 0, 0, 0, 0, 0, 0, 0, 0])
    assert sniff_mime_type(jpeg, "application/octet-stream", "IMG_5626") == "image/jpeg"

  async def test_falls_back_to_the_filename_when_the_bytes_say_nothing(self) -> None:
    assert sniff_mime_type(b"not a known header at all", "application/octet-stream", "faktura.pdf") == "application/pdf"

  async def test_keeps_the_declared_type_when_nothing_else_identifies_it(self) -> None:
    assert sniff_mime_type(b"mystery bytes", "text/plain", "anteckning") == "text/plain"


class TestIngestMailCandidateOverSeveralAttachments:
  """Whichever attachment is stored is filed under its own identity, or the sibling is blocked by the unique key."""

  async def test_files_the_attachment_it_actually_stored_not_the_first_one(self, door: Door) -> None:
    door.fetch_answers = [None, {"filename": "ignored-by-caller.pdf", "mimeType": "application/pdf", "bytes": b"%PDF-1.4 fake"}]

    result = await door.ingest(attachmentIds=["att-1", "att-2"], attachmentNames=["first.pdf", "second.pdf"])

    [row] = await door.mail_hunt_items()
    assert row["channel_context"]["mail_attachment_id"] == "att-2"
    assert row["channel_context"]["mail_file_key"] == "msg-1::att-2"
    assert result is not None
    assert result["fileName"] == "second.pdf"


class TestHuntedMailArrivals:
  async def arrivals(self, d: Door) -> list[dict[str, Any]]:
    result = await d.session.execute(text("SELECT * FROM arrivals WHERE company_id = :c"), {"c": d.company})
    return [dict(r) for r in result.mappings()]

  async def outputs(self, d: Door) -> set[tuple[str, str, int]]:
    result = await d.session.execute(text("SELECT output_kind, output_id::text, position FROM arrival_outputs WHERE company_id = :c"), {"c": d.company})
    return {(kind, output, position) for kind, output, position in result}

  async def test_records_the_hunted_message_envelope_as_a_mailbox_arrival_and_links_the_filed_attachment(self, door: Door) -> None:
    filed = await door.ingest(messageId="gmail-msg-1")
    assert filed is not None

    [arrival] = await self.arrivals(door)
    assert (arrival["source"], arrival["source_ref"], arrival["subject"]) == ("mailbox", "gmail-msg-1", "Ditt kvitto")
    assert arrival["received_at"] == datetime(2026, 5, 2, 10, 0, tzinfo=UTC)
    assert arrival["sender"] == {"from": "no-reply@circlek.se"}
    # The hunt never keeps the body.
    assert (arrival["message_text"], arrival["original_path"]) == (None, None)
    assert arrival["fetched_by"] == {"type": "system", "label": "receipt-hunt"}
    meta = arrival["source_meta"]
    assert (meta["provider"], meta["mailbox"], meta["connection_id"]) == ("gmail", "ekonomi@nordvik.se", "conn-1")
    assert await self.outputs(door) == {("document", filed["documentId"], 0), ("inbox_item", filed["inboxItemId"], 0)}

  async def test_links_a_deduplicated_receipt_to_the_item_that_already_holds_it(self, door: Door) -> None:
    original, item = await deduplicated_original(door, with_inbox_item=True)
    assert await door.ingest() is None
    assert await self.outputs(door) == {("document", original, 0), ("inbox_item", str(item), 0)}

  async def test_records_a_microsoft_mailbox_through_the_same_door_with_the_provider_in_source_meta(self, door: Door) -> None:
    await door.ingest(provider="microsoft", messageId="AAMkAD-1")
    [arrival] = await self.arrivals(door)
    assert (arrival["source"], arrival["source_ref"], arrival["source_meta"]["provider"]) == ("mailbox", "AAMkAD-1", "microsoft")
