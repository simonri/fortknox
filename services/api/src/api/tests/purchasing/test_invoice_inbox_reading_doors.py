"""Ports of three invoice-inbox suites new at f55bc8614 (src/extensions/general/invoice-inbox/__tests__):
queued-item-takeover (3 cases), purchase-category-survives-retry (3) and upload-arrival (3): one document is one inbox item,
"Tolka om" keeps what a person decided, and the upload doors record how the document came in.

The model call, the AI entitlement and the inbox quota are faked as in the upload suites; the rows the TS captured off its
mock are read back from the database. Three Python-only cases hold a door without a delivery key and the deferred reading
to the same rules."""

import json
from typing import Any
from uuid import UUID

import pytest
from api.agent import service as agent_service
from api.models.user import User
from api.supplier_invoices import upload_and_extract as pipeline
from api.supplier_invoices.extract_invoice_fields import empty_result
from api.tests.banking.conftest import insert_document, insert_inbox_item
from api.tests.fixtures.pg import Seeded, insert_fiscal_period, insert_posted_journal_entry
from api.tests.fixtures.receipt_images import receipt_image
from api.tests.purchasing.conftest import fetch_row
from api.tests.purchasing.inbox_harness import body_of, make_ctx, make_request, multipart_request, quota, route
from api.tests.purchasing.test_invoice_inbox_upload_routes import EXTRACTION_SUCCESS, Ai, Signed, Storage, ai, complete_body, make_pdf, signed, storage
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio

__all__ = ["ai", "quota", "signed", "storage"]

FRESH = EXTRACTION_SUCCESS["data"]
CHOICE = {"code": "expense.equipment.tools", "source": "person", "set_at": "2026-10-15T09:00:00.000Z", "set_via": "dashboard"}
PERSON_FIELDS = ["invoice.invoiceNumber", "totals.total"]
CORRECTED = {
  **FRESH,
  "invoice": {**FRESH["invoice"], "invoiceNumber": "F-77"},
  "totals": {"subtotal": 100, "vatAmount": 25, "total": 120},
  "personFields": PERSON_FIELDS,
}


async def item_count(session: AsyncSession, company: UUID) -> int:
  return (await session.execute(text("SELECT count(*) FROM invoice_inbox_items WHERE company_id = :c"), {"c": company})).scalar_one()


# ── queued-item-takeover.test.ts ─────────────────────────────────────────────────────────────────────────────────


class TestOneItemPerDocument:
  """processArchivedDocument files one item per document (crm#1413)"""

  FILE = {"name": "kvitto.png", "buffer": b"\x00" * 8, "type": "image/png"}

  async def process(
    self, session: AsyncSession, company: UUID, user: User, document: UUID, source: pipeline.Source, meta: dict[str, Any] | None = None, **doc: Any
  ) -> dict[str, Any]:
    return await pipeline.process_archived_document(
      session, str(user.id), str(company), {"id": str(document), "mime_type": "image/png", **doc}, self.FILE, source, meta
    )

  async def test_takes_over_the_item_arkiv_queued_while_the_reading_ran_with_the_email_fields_and_inserts_nothing(
    self, session: AsyncSession, company: UUID, user: User, ai: Ai
  ) -> None:
    document = await insert_document(session, company, user.id)
    queued = await insert_inbox_item(session, company, user.id, document_id=document, channel_context=json.dumps({"intake_source": "intake_email"}))
    meta = {"from": "sender@example.com", "subject": "Kvitto", "kindHint": "receipt", "resendEmailId": "em-1", "resendAttachmentId": "att-1"}
    result = await self.process(session, company, user, document, "email", meta)
    assert (result["document_id"], result["inbox_item_id"]) == (str(document), str(queued))
    assert await item_count(session, company) == 1
    row = await fetch_row(session, "invoice_inbox_items", queued)
    assert row is not None
    assert {k: row[k] for k in ("source", "email_from", "email_subject", "kind_hint", "resend_email_id", "resend_attachment_id", "channel_context")} == {
      "source": "email",
      "email_from": "sender@example.com",
      "email_subject": "Kvitto",
      "kind_hint": "receipt",
      "resend_email_id": "em-1",
      "resend_attachment_id": "att-1",
      "channel_context": None,
    }
    assert row["extracted_data"] == empty_result()

  async def test_takes_over_a_queued_item_for_a_door_without_a_delivery_key(self, session: AsyncSession, company: UUID, user: User, ai: Ai) -> None:
    # Python-only: with a delivery key the unique index alone would answer the queued row.
    document = await insert_document(session, company, user.id)
    queued = await insert_inbox_item(session, company, user.id, document_id=document)
    result = await self.process(session, company, user, document, "upload")
    assert result["inbox_item_id"] == str(queued)
    assert await item_count(session, company) == 1

  async def test_files_its_own_item_when_nothing_is_queued_on_the_document(self, session: AsyncSession, company: UUID, user: User, ai: Ai) -> None:
    document = await insert_document(session, company, user.id)
    result = await self.process(session, company, user, document, "upload")
    row = await fetch_row(session, "invoice_inbox_items", result["inbox_item_id"])
    assert row is not None
    assert (row["document_id"], row["source"]) == (document, "upload")
    assert await item_count(session, company) == 1

  async def test_books_an_item_filed_for_a_deduplicated_document_a_verifikat_already_holds_at_birth(
    self, session: AsyncSession, company: UUID, user: User, ai: Ai
  ) -> None:
    # The same bytes again, onto a document already on an imported verifikat and with no item of its own: filed open, it
    # waited in Behöver dig while the worklist badge and the MCP list counted it handled.
    period = await insert_fiscal_period(session, user.id, company)
    entry = await insert_posted_journal_entry(session, Seeded(user.id, company, period), voucher_number=1)
    document = await insert_document(session, company, user.id, journal_entry_id=entry)
    result = await self.process(session, company, user, document, "email", {"from": "sender@example.com"}, deduplicated=True)
    row = await fetch_row(session, "invoice_inbox_items", result["inbox_item_id"])
    assert row is not None and row["created_journal_entry_id"] == entry


# ── purchase-category-survives-retry.test.ts ─────────────────────────────────────────────────────────────────────


class TestRetryKeepsWhatAPersonDecided:
  async def retry(self, session: AsyncSession, company: UUID, user: User, reading: dict[str, Any] | None) -> tuple[dict[str, Any], dict[str, Any], Any]:
    """The answered reading, the item's and the document's."""
    document = await insert_document(session, company, user.id)
    item_id = str(await insert_inbox_item(session, company, user.id, document_id=document, extracted_data=json.dumps(reading) if reading is not None else None))
    ctx, _, _ = make_ctx(session, company, user.id)
    response = await route("POST", "/items/:id/retry-extraction")(make_request("POST", f"/items/{item_id}/retry-extraction", query={"_id": item_id}), ctx)
    assert response.status_code == 200
    row, archived = await fetch_row(session, "invoice_inbox_items", item_id), await fetch_row(session, "document_attachments", document)
    assert row is not None and archived is not None
    return body_of(response)["data"]["extracted_data"], row["extracted_data"], archived["extracted_data"]

  @pytest.fixture(autouse=True)
  def fresh(self, ai: Ai, storage: Storage) -> None:
    ai.result = EXTRACTION_SUCCESS

  async def test_writes_the_fresh_reading_with_the_persons_choice_carried_over(self, session: AsyncSession, company: UUID, user: User) -> None:
    answered, written, _ = await self.retry(session, company, user, {"totals": {"total": 1}, "purchaseCategory": CHOICE})
    assert (written["totals"]["total"], written["purchaseCategory"]) == (125, CHOICE)
    assert answered["purchaseCategory"] == CHOICE

  async def test_keeps_the_fields_a_person_corrected_and_mirrors_them_onto_the_document(self, session: AsyncSession, company: UUID, user: User) -> None:
    _, written, document = await self.retry(session, company, user, CORRECTED)
    assert written["supplier"]["name"] == "Acme AB"
    assert (written["invoice"]["invoiceNumber"], written["invoice"]["invoiceDate"]) == ("F-77", "2026-05-01")
    assert (written["totals"]["total"], written["totalSource"], written["personFields"]) == (120, None, PERSON_FIELDS)
    assert document == written

  async def test_writes_the_fresh_reading_as_it_is_when_there_was_no_choice(self, session: AsyncSession, company: UUID, user: User) -> None:
    _, written, document = await self.retry(session, company, user, None)
    assert "purchaseCategory" not in written
    assert "personFields" not in written
    assert written == document == FRESH


class TestDeferredReadingKeepsWhatAPersonDecided:
  """Python-only: the staged upload's worker, which reads while the item is already on the page."""

  async def run(self, session: AsyncSession, company: UUID, user: User, reading: dict[str, Any] | None) -> tuple[dict[str, Any], Any]:
    document = await insert_document(session, company, user.id)
    item_id = await insert_inbox_item(
      session, company, user.id, status="processing", document_id=document, extracted_data=json.dumps(reading) if reading is not None else None
    )
    job = {
      "itemId": str(item_id),
      "documentId": str(document),
      "companyId": str(company),
      "correlationId": "33333333-3333-4333-8333-333333333333",
      "fileName": "f.pdf",
      "fileType": "application/pdf",
      "storagePath": None,
      "pageCount": 1,
      "gatedByPageCount": False,
      "maxAutoExtractPages": 8,
      "emailContext": {"subject": "Faktura", "receivedAt": "2026-11-07T07:41:00.000Z"},
    }
    await pipeline.run_deferred_extraction(session, job, make_pdf(1))
    row, archived = await fetch_row(session, "invoice_inbox_items", item_id), await fetch_row(session, "document_attachments", document)
    assert row is not None and archived is not None
    assert row["status"] == "received"
    return row, archived

  async def test_carries_the_persons_corrections_and_reads_with_the_mail_then_checks_the_bank(
    self, session: AsyncSession, company: UUID, user: User, ai: Ai, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    checked: list[str] = []

    async def propose(_session: Any, _company_id: Any, item_id: Any, _log: Any = None) -> None:
      checked.append(str(item_id))

    monkeypatch.setattr(agent_service, "propose_bank_match_for_inbox_item", propose)
    ai.result = EXTRACTION_SUCCESS
    row, document = await self.run(session, company, user, CORRECTED)
    assert ai.calls[0]["email_context"] == {"subject": "Faktura", "receivedAt": "2026-11-07T07:41:00.000Z"}
    assert row["extracted_data"]["invoice"]["invoiceNumber"] == "F-77"
    assert document["extracted_data"] == row["extracted_data"]
    assert checked == [str(row["id"])]

  async def test_a_reading_that_raises_is_stamped_as_a_failure_of_ours(self, session: AsyncSession, company: UUID, user: User, ai: Ai) -> None:
    ai.result = RuntimeError("boom")
    row, document = await self.run(session, company, user, None)
    assert row["extracted_data"] == empty_result()
    assert document["extraction_model"].startswith("failed:")
    assert "provider_unavailable" not in document["extraction_model"]


# ── upload-arrival.test.ts ───────────────────────────────────────────────────────────────────────────────────────


class TestUploadDoorsRecordAnArrival:
  async def arrival(self, session: AsyncSession, company: UUID) -> tuple[dict[str, Any], list[tuple[str, str]]]:
    row = dict((await session.execute(text("SELECT * FROM arrivals WHERE company_id = :c"), {"c": company})).mappings().one())
    outputs = await session.execute(text("SELECT output_kind, output_id FROM arrival_outputs WHERE arrival_id = :a ORDER BY output_kind"), {"a": row["id"]})
    return row, [(o[0], str(o[1])) for o in outputs]

  def upload(self) -> Any:
    return multipart_request("/upload", {"file": ("kvitto.jpg", receipt_image("jpeg"), "image/jpeg")})

  async def test_post_upload_the_uploaded_document_is_its_own_original_linked_with_its_inbox_item(
    self, session: AsyncSession, company: UUID, user: User, ai: Ai
  ) -> None:
    ctx, _, _ = make_ctx(session, company, user.id)
    response = await route("POST", "/upload")(self.upload(), ctx)
    assert response.status_code == 200
    data = body_of(response)["data"]
    document = await fetch_row(session, "document_attachments", data["document_id"])
    assert document is not None
    row, outputs = await self.arrival(session, company)
    assert {k: row[k] for k in ("source", "source_ref", "original_path", "original_sha256", "fetched_by")} == {
      "source": "upload",
      "source_ref": data["document_id"],
      "original_path": document["storage_path"],
      "original_sha256": document["sha256_hash"],
      "fetched_by": {"type": "user", "user_id": str(user.id)},
    }
    assert outputs == [("document", data["document_id"]), ("inbox_item", data["inbox_item_id"])]

  async def test_post_upload_complete_the_direct_upload_records_the_same_arrival(
    self, session: AsyncSession, company: UUID, user: User, signed: Signed
  ) -> None:
    document = await insert_document(session, company, user.id)
    item_id = await insert_inbox_item(session, company, user.id, document_id=document)
    signed.pipeline_result = {"document_id": str(document), "inbox_item_id": str(item_id), "status": "processing", "extracted_data": None}
    ctx, _, _ = make_ctx(session, company, user.id)
    response = await route("POST", "/upload/complete")(make_request("POST", "/upload/complete", complete_body()), ctx)
    assert response.status_code == 200
    row, outputs = await self.arrival(session, company)
    assert (row["source"], row["source_ref"], row["original_path"]) == ("upload", str(document), f"documents/{company}/{user.id}/{document}.pdf")
    assert outputs == [("document", str(document)), ("inbox_item", str(item_id))]

  async def test_answers_the_upload_as_before_when_the_arrival_cannot_be_recorded(self, session: AsyncSession, company: UUID, user: User, ai: Ai) -> None:
    ctx, _, _ = make_ctx(session, company, user.id)
    await session.execute(text("ALTER TABLE arrivals RENAME TO arrivals_gone"))
    try:
      response = await route("POST", "/upload")(self.upload(), ctx)
    finally:
      await session.execute(text("ALTER TABLE arrivals_gone RENAME TO arrivals"))
    assert response.status_code == 200
    assert body_of(response)["data"]["status"] == "processing"
