"""Ports of the invoice-inbox upload suites (src/extensions/general/invoice-inbox/__tests__): upload-signed-route
(15 cases at f55bc8614, the two removed 401 cases kept), upload-page-count-gate (6; the it.each rows parametrized),
sandbox-skip-extraction (5) and retry-extraction (12).

The TS mocked extractInvoiceFields (the model call), hasCapability, getAiStatus, the inbox quota and, per suite, the
document service or the pipeline; the same seams are monkeypatched here. Uploads otherwise archive for real (into the
test's own files folder), and the rows the TS captured off its mock are read back from the database. The deferred
extraction runs in-process (no JobQueueManager in a test), where the TS awaited it with vi.waitFor.
"""

import io
import json
import types
from datetime import UTC, datetime
from typing import Any
from uuid import UUID, uuid4

import pypdfium2 as pdfium
import pytest
from api.agent import service as agent_service
from api.ai import config as ai_config
from api.bookkeeping import document_service
from api.bookkeeping.document_service import DocumentServiceError, StoredObject
from api.common.js_error import error_with
from api.companies import capabilities
from api.models.user import User
from api.rate_limit.inbox import InboxLimitResult
from api.supplier_invoices import service as purchasing
from api.supplier_invoices import upload_and_extract as pipeline
from api.supplier_invoices.extract_invoice_fields import empty_result
from api.tests.banking.conftest import insert_document, insert_inbox_item, replica
from api.tests.fixtures.receipt_images import receipt_image
from api.tests.purchasing.conftest import fetch_row
from api.tests.purchasing.inbox_harness import Quota, body_of, make_ctx, make_request, multipart_request, quota, route
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio

__all__ = ["quota"]


def make_pdf(pages: int) -> bytes:
  """`pages` pages; the last one 400x600, so a slice can be seen to have kept it."""
  pdf = pdfium.PdfDocument.new()
  for _ in range(pages - 1):
    pdf.new_page(612, 792)
  pdf.new_page(400, 600)
  out = io.BytesIO()
  pdf.save(out)
  return out.getvalue()


def pdf_pages(buffer: bytes) -> list[tuple[float, float]]:
  pdf = pdfium.PdfDocument(buffer)
  return [pdf[i].get_size() for i in range(len(pdf))]


class Ai:
  """extractInvoiceFields, hasCapability('ai') and getAiStatus as the TS suites mocked them: entitled, configured, a
  native-PDF backend, and an extraction that answers the empty skeleton."""

  def __init__(self, monkeypatch: pytest.MonkeyPatch) -> None:
    self.calls: list[dict[str, Any]] = []
    self.result: dict[str, Any] | Exception = {"data": empty_result(), "rawText": "ok"}
    self.entitled = True
    self.configured = True

    async def extract(**kwargs: Any) -> dict[str, Any]:
      self.calls.append(kwargs)
      if isinstance(self.result, Exception):
        raise self.result
      return json.loads(json.dumps(self.result))

    async def has_capability(_session: Any, _company_id: Any, key: str) -> bool:
      return self.entitled

    def status() -> Any:
      return types.SimpleNamespace(configured=self.configured, capabilities=types.SimpleNamespace(pdf_native=True))

    monkeypatch.setattr(purchasing, "extract_invoice_fields", extract)
    monkeypatch.setattr(capabilities, "has_capability", has_capability)
    monkeypatch.setattr(ai_config, "get_ai_status", status)


@pytest.fixture
def ai(monkeypatch: pytest.MonkeyPatch, quota: Quota) -> Ai:
  return Ai(monkeypatch)


async def item_of(session: AsyncSession, item_id: str) -> dict[str, Any]:
  return await fetch_row(session, "invoice_inbox_items", item_id)


async def sandbox(session: AsyncSession, company: UUID, user: User) -> None:
  await session.execute(
    text("INSERT INTO company_settings (company_id, user_id, is_sandbox) VALUES (:c, :u, true) ON CONFLICT (company_id) DO UPDATE SET is_sandbox = true"),
    {"c": company, "u": user.id},
  )


async def history_types(session: AsyncSession, company: UUID) -> list[tuple[str, dict[str, Any]]]:
  rows = await session.execute(text("SELECT event_type, payload FROM processing_history WHERE company_id = :c ORDER BY occurred_at"), {"c": company})
  return [(r[0], r[1]) for r in rows.all()]


# ── upload-page-count-gate.test.ts ───────────────────────────────────────────────────────────────────────────────


class TestDetectedReceiptMimePropagation:
  @pytest.mark.parametrize(("source", "deferred"), [("multipart", False), ("multipart", True), ("signed", False), ("signed", True)])
  async def test_uses_archived_mime_for_extraction(self, session: AsyncSession, company: UUID, user: User, ai: Ai, source: str, deferred: bool) -> None:
    buffer = receipt_image("jpeg")
    file = {"name": "receipt.png", "buffer": buffer, "type": "image/png"}
    if source == "multipart":
      await pipeline.upload_and_extract(session, str(user.id), str(company), file, "upload", None, None, {"deferExtraction": deferred})
    else:
      document = {"id": str(await insert_document(session, company, user.id)), "mime_type": "image/jpeg"}
      await pipeline.process_archived_document(session, str(user.id), str(company), document, file, "upload", None, None, {"deferExtraction": deferred})
    assert len(ai.calls) == 1
    assert (ai.calls[0]["buffer"], ai.calls[0]["mime_type"], ai.calls[0]["file_name"]) == (buffer, "image/jpeg", "receipt.png")
    ingested = [p for t, p in await history_types(session, company) if t == "DocumentIngested"]
    assert ingested[0]["mime_type"] == "image/jpeg"


class TestTheMailADocumentCameWithReachesItsReading:
  @pytest.mark.parametrize("deferred", [False, True])
  async def test_passes_the_subject_and_received_time_to_the_extraction(
    self, session: AsyncSession, company: UUID, user: User, ai: Ai, deferred: bool
  ) -> None:
    file = {"name": "invoice.jpg", "buffer": receipt_image("jpeg"), "type": "image/jpeg"}
    mail = {"from": "billing@example.com", "subject": "Your invoice of Nov 7, 2026", "receivedAt": "2026-11-07T07:41:00.000Z"}
    await pipeline.upload_and_extract(session, str(user.id), str(company), file, "email", mail, None, {"deferExtraction": deferred})
    assert [call["email_context"] for call in ai.calls] == [{"subject": "Your invoice of Nov 7, 2026", "receivedAt": "2026-11-07T07:41:00.000Z"}]

  async def test_gives_an_upload_without_a_mail_no_email_context(self, session: AsyncSession, company: UUID, user: User, ai: Ai) -> None:
    file = {"name": "receipt.jpg", "buffer": receipt_image("jpeg"), "type": "image/jpeg"}
    await pipeline.upload_and_extract(session, str(user.id), str(company), file, "upload")
    assert [call["email_context"] for call in ai.calls] == [{"subject": None, "receivedAt": None}]


def upload_req(pdf: bytes, name: str, **fields: str) -> Any:
  return multipart_request("/upload", {"file": (name, pdf, "application/pdf"), **fields})


class TestStagedExtractionPageCountGate:
  async def test_defers_long_pdfs_responds_processing_then_slices_to_8_pages_incl_the_last_and_flips_to_received(
    self, session: AsyncSession, company: UUID, user: User, ai: Ai
  ) -> None:
    ctx, _, _ = make_ctx(session, company, user.id)
    response = await route("POST", "/upload")(upload_req(make_pdf(10), "10-page.pdf"), ctx)
    assert response.status_code == 200
    data = body_of(response)["data"]
    # The receipt ack: the row exists, extraction has not landed, nothing is reported skipped.
    assert (data["status"], data["extracted_data"], data["extraction_skipped"], data["skip_reason"], data["page_count"]) == (
      "processing",
      None,
      False,
      None,
      10,
    )

    # The deferred extraction read the slice: the first 7 pages plus the LAST (400x600) one.
    sent = pdf_pages(ai.calls[0]["buffer"])
    assert len(sent) == 8
    assert sent[7] == (400, 600)
    row = await item_of(session, data["inbox_item_id"])
    assert (row["status"], row["extraction_skipped"]) == ("received", False)
    assert row["extracted_data"]["pages"] == {"total": 10, "analyzed": 8}

  async def test_defers_pdfs_at_or_below_the_native_page_budget_and_extracts_the_full_buffer(
    self, session: AsyncSession, company: UUID, user: User, ai: Ai
  ) -> None:
    ctx, _, _ = make_ctx(session, company, user.id)
    response = await route("POST", "/upload")(upload_req(make_pdf(6), "6-page.pdf"), ctx)
    data = body_of(response)["data"]
    assert (data["status"], data["extraction_skipped"], data["skip_reason"], data["page_count"]) == ("processing", False, None, 6)
    assert len(pdf_pages(ai.calls[0]["buffer"])) == 6
    row = await item_of(session, data["inbox_item_id"])
    assert row["status"] == "received"
    assert "pages" not in row["extracted_data"]


class TestDeferredWorkerKeepsAPersonsPurchaseCategory:
  async def test_carries_a_choice_made_while_the_row_waited_onto_the_flipped_reading(
    self, session: AsyncSession, company: UUID, user: User, ai: Ai, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    choice = {"code": "expense.office.supplies", "source": "person", "set_at": "2026-10-15T09:00:00.000Z", "set_via": "dashboard"}
    proposed: list[tuple[str, str, str]] = []

    async def extract_while_a_person_chooses(**kwargs: Any) -> dict[str, Any]:
      ai.calls.append(kwargs)
      chosen = await session.execute(
        text("UPDATE invoice_inbox_items SET extracted_data = CAST(:d AS jsonb) WHERE company_id = :c AND status = 'processing'"),
        {"d": json.dumps({"totals": {"total": 1}, "purchaseCategory": choice}), "c": company},
      )
      assert chosen.rowcount == 1
      return {"data": empty_result(), "rawText": "ok"}

    async def propose(_session: Any, company_id: Any, item_id: Any, _log: Any = None) -> None:
      proposed.append((str(company_id), str(item_id), (await item_of(session, str(item_id)))["status"]))

    monkeypatch.setattr(purchasing, "extract_invoice_fields", extract_while_a_person_chooses)
    monkeypatch.setattr(agent_service, "propose_bank_match_for_inbox_item", propose)

    ctx, _, _ = make_ctx(session, company, user.id)
    response = await route("POST", "/upload")(upload_req(make_pdf(6), "6-page.pdf"), ctx)
    assert response.status_code == 200
    item_id = body_of(response)["data"]["inbox_item_id"]
    row = await item_of(session, item_id)
    assert row["status"] == "received"
    assert row["extracted_data"]["purchaseCategory"] == choice
    # The rest is the fresh reading, not the one that stood there.
    assert row["extracted_data"]["totals"] == empty_result()["totals"]
    # Then the bank is checked for the item's payment, once the row is flipped.
    assert proposed == [(str(company), item_id, "received")]


# ── sandbox-skip-extraction.test.ts ──────────────────────────────────────────────────────────────────────────────


class TestSandboxSkipsExtraction:
  async def test_upload_skips_extraction_and_reports_skip_reason_sandbox(
    self, session: AsyncSession, company: UUID, user: User, ai: Ai, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    checked: list[tuple[Any, Any]] = []

    async def propose(_session: Any, company_id: Any, item_id: Any, _log: Any = None) -> None:
      checked.append((company_id, item_id))

    monkeypatch.setattr(agent_service, "propose_bank_match_for_inbox_item", propose)
    await sandbox(session, company, user)
    ctx, _, _ = make_ctx(session, company, user.id)
    response = await route("POST", "/upload")(upload_req(make_pdf(1), "receipt.pdf"), ctx)
    assert response.status_code == 200
    data = body_of(response)["data"]
    assert ai.calls == []
    assert (data["extraction_skipped"], data["skip_reason"]) == (True, "sandbox")
    # The item has its (empty) reading: the bank is checked for its payment.
    assert checked == [(str(company), data["inbox_item_id"])]
    assert (await item_of(session, data["inbox_item_id"]))["extraction_skipped"] is True

  async def test_upload_defers_extraction_for_non_sandbox_companies_responds_processing_then_flips(
    self, session: AsyncSession, company: UUID, user: User, ai: Ai
  ) -> None:
    ctx, _, _ = make_ctx(session, company, user.id)
    response = await route("POST", "/upload")(upload_req(make_pdf(1), "receipt.pdf"), ctx)
    data = body_of(response)["data"]
    assert (data["status"], data["extracted_data"], data["extraction_skipped"], data["skip_reason"]) == ("processing", None, False, None)
    assert len(ai.calls) == 1
    row = await item_of(session, data["inbox_item_id"])
    assert (row["status"], row["extraction_skipped"]) == ("received", False)

  async def test_retry_extraction_returns_409_with_a_swedish_message_when_the_company_is_a_sandbox(
    self, session: AsyncSession, company: UUID, user: User, ai: Ai
  ) -> None:
    await sandbox(session, company, user)
    item_id = str(await insert_inbox_item(session, company, user.id, document_id=await insert_document(session, company, user.id)))
    ctx, _, _ = make_ctx(session, company, user.id)
    response = await route("POST", "/items/:id/retry-extraction")(make_request("POST", f"/items/{item_id}/retry-extraction", query={"_id": item_id}), ctx)
    assert response.status_code == 409
    assert "sandlådan" in body_of(response)["error"]
    assert ai.calls == []


class TestFreeTierSkipsExtraction:
  async def test_upload_skips_extraction_with_skip_reason_no_ai_entitlement(self, session: AsyncSession, company: UUID, user: User, ai: Ai) -> None:
    ai.entitled = False
    ctx, _, _ = make_ctx(session, company, user.id)
    data = body_of(await route("POST", "/upload")(upload_req(make_pdf(1), "receipt.pdf"), ctx))["data"]
    assert ai.calls == []
    assert (data["extraction_skipped"], data["skip_reason"]) == (True, "no_ai_entitlement")
    assert (await item_of(session, data["inbox_item_id"]))["extraction_skipped"] is True

  async def test_retry_extraction_hard_blocks_with_403_capability_blocked(self, session: AsyncSession, company: UUID, user: User, ai: Ai) -> None:
    ai.entitled = False
    item_id = str(await insert_inbox_item(session, company, user.id, document_id=await insert_document(session, company, user.id)))
    ctx, _, _ = make_ctx(session, company, user.id)
    response = await route("POST", "/items/:id/retry-extraction")(make_request("POST", f"/items/{item_id}/retry-extraction", query={"_id": item_id}), ctx)
    body = body_of(response)
    assert (response.status_code, body["capability_blocked"], body["capability"]) == (403, True, "ai")
    assert ai.calls == []


# ── retry-extraction.test.ts ─────────────────────────────────────────────────────────────────────────────────────

EXTRACTION_SUCCESS: dict[str, Any] = {
  "data": {
    "supplier": {"name": "Acme AB", "orgNumber": None, "vatNumber": None, "address": None, "bankgiro": None, "plusgiro": None},
    "invoice": {"invoiceNumber": "F-1", "invoiceDate": "2026-05-01", "dueDate": None, "paymentReference": None, "currency": "SEK"},
    "lineItems": [],
    "totals": {"subtotal": 100, "vatAmount": 25, "total": 125},
    "vatBreakdown": [],
    "confidence": 1,
  },
  "rawText": "mock",
}


class Storage:
  def __init__(self, monkeypatch: pytest.MonkeyPatch) -> None:
    self.result = StoredObject(b"\x01\x02\x03", None, "path/to.pdf")
    self.calls: list[str] = []

    async def download(path: str, _company_id: Any) -> StoredObject:
      self.calls.append(path)
      return self.result

    monkeypatch.setattr(document_service, "download_document_object", download)


@pytest.fixture
def storage(monkeypatch: pytest.MonkeyPatch) -> Storage:
  return Storage(monkeypatch)


class TestRetryExtraction:
  async def retry(self, session: AsyncSession, company: UUID, user: User, item_id: str) -> Any:
    ctx, _, _ = make_ctx(session, company, user.id)
    return await route("POST", "/items/:id/retry-extraction")(make_request("POST", f"/items/{item_id}/retry-extraction", query={"_id": item_id}), ctx)

  async def with_document(self, session: AsyncSession, company: UUID, user: User, **columns: Any) -> str:
    return str(await insert_inbox_item(session, company, user.id, document_id=await insert_document(session, company, user.id), **columns))

  async def test_returns_401_when_no_context(self) -> None:
    response = await route("POST", "/items/:id/retry-extraction")(make_request("POST", "/items/i/retry-extraction", query={"_id": "i"}), None)
    assert response.status_code == 401

  async def test_returns_429_when_the_per_company_rate_limit_is_exceeded(self, session: AsyncSession, company: UUID, user: User, ai: Ai, quota: Quota) -> None:
    quota.result = InboxLimitResult(ok=False, retry_after_sec=30, scope="minute")
    response = await self.retry(session, company, user, str(uuid4()))
    assert response.status_code == 429
    assert "för många" in body_of(response)["error"].lower()
    assert response.headers["Retry-After"] == "30"

  async def test_returns_404_when_the_inbox_item_is_missing(self, session: AsyncSession, company: UUID, user: User, ai: Ai) -> None:
    assert (await self.retry(session, company, user, str(uuid4()))).status_code == 404

  async def test_returns_409_when_already_booked_as_supplier_invoice(self, session: AsyncSession, company: UUID, user: User, ai: Ai) -> None:
    async with replica(session):
      item_id = await self.with_document(session, company, user, created_supplier_invoice_id=uuid4())
    response = await self.retry(session, company, user, item_id)
    assert response.status_code == 409
    assert "redan bokfört" in body_of(response)["error"].lower()

  async def test_hard_blocks_with_403_capability_blocked_when_the_company_lacks_the_ai_capability(
    self, session: AsyncSession, company: UUID, user: User, ai: Ai
  ) -> None:
    ai.entitled = False
    response = await self.retry(session, company, user, await self.with_document(session, company, user))
    body = body_of(response)
    assert (response.status_code, body["capability_blocked"], body["capability"]) == (403, True, "ai")
    assert ai.calls == []

  async def test_returns_400_when_the_item_has_no_attached_document(self, session: AsyncSession, company: UUID, user: User, ai: Ai) -> None:
    response = await self.retry(session, company, user, str(await insert_inbox_item(session, company, user.id)))
    assert response.status_code == 400
    assert "Ingen bilaga" in body_of(response)["error"]

  async def test_returns_200_with_re_extracted_data_on_the_happy_path(self, session: AsyncSession, company: UUID, user: User, ai: Ai, storage: Storage) -> None:
    ai.result = EXTRACTION_SUCCESS
    response = await self.retry(session, company, user, await self.with_document(session, company, user))
    assert response.status_code == 200
    assert body_of(response)["data"]["extracted_data"]["totals"]["total"] == 125
    # An item with no mail is read with no email context, as an upload is.
    assert ai.calls[0]["email_context"] == {"subject": None, "receivedAt": None}

  async def test_returns_404_and_reads_nothing_when_the_document_key_is_not_inside_the_company(
    self, session: AsyncSession, company: UUID, user: User, ai: Ai, storage: Storage
  ) -> None:
    item_id = await self.with_document(session, company, user)
    async with replica(session):
      await session.execute(
        text("""
          UPDATE document_attachments SET storage_path = 'documents/' || gen_random_uuid() || '/' || gen_random_uuid() || '/to.pdf'
           WHERE id = (SELECT document_id FROM invoice_inbox_items WHERE id = :id)
        """),
        {"id": item_id},
      )
    response = await self.retry(session, company, user, item_id)
    assert response.status_code == 404
    assert (storage.calls, ai.calls) == ([], [])

  async def test_reads_again_with_the_mail_the_item_came_with_as_on_arrival(
    self, session: AsyncSession, company: UUID, user: User, ai: Ai, storage: Storage
  ) -> None:
    # crm#1749
    ai.result = EXTRACTION_SUCCESS
    mail = {"email_subject": "Your invoice of Nov 7, 2026", "email_received_at": datetime(2026, 11, 7, 7, 41, tzinfo=UTC)}
    assert (await self.retry(session, company, user, await self.with_document(session, company, user, **mail))).status_code == 200
    assert ai.calls[0]["email_context"] == {"subject": "Your invoice of Nov 7, 2026", "receivedAt": "2026-11-07T07:41:00.000Z"}

  async def test_stamps_a_manual_retry_that_hits_another_outage_so_the_sweep_picks_it_up_again(
    self, session: AsyncSession, company: UUID, user: User, ai: Ai, storage: Storage
  ) -> None:
    ai.result = {"data": empty_result(), "rawText": None, "model": None, "failure": "provider_unavailable"}
    item_id = await self.with_document(session, company, user)
    assert (await self.retry(session, company, user, item_id)).status_code == 200
    row = await item_of(session, item_id)
    document = await fetch_row(session, "document_attachments", row["document_id"])
    assert document["extraction_model"] == "failed:provider_unavailable"
    # The item is received with its empty reading, not an error: the Inkorg then says the AI service did not respond.
    assert (row["status"], row["error_message"], row["extraction_skipped"]) == ("received", None, False)

  async def test_re_links_the_supplier_on_retry_matching_a_foreign_supplier_by_vat_number(
    self, session: AsyncSession, company: UUID, user: User, ai: Ai, storage: Storage
  ) -> None:
    adobe = (
      await session.execute(
        text("INSERT INTO suppliers (company_id, user_id, name, vat_number) VALUES (:c, :u, 'Adobe', 'IE6364992H') RETURNING id"), {"c": company, "u": user.id}
      )
    ).scalar_one()
    ai.result = {
      **EXTRACTION_SUCCESS,
      "data": {
        **EXTRACTION_SUCCESS["data"],
        "supplier": {**EXTRACTION_SUCCESS["data"]["supplier"], "name": "Adobe Systems Software Ireland Ltd", "vatNumber": "IE6364992H"},
      },
    }
    item_id = await self.with_document(session, company, user)
    assert (await self.retry(session, company, user, item_id)).status_code == 200
    assert (await item_of(session, item_id))["matched_supplier_id"] == adobe

  async def test_leaves_a_hand_picked_supplier_alone_when_the_retry_finds_no_match(
    self, session: AsyncSession, company: UUID, user: User, ai: Ai, storage: Storage
  ) -> None:
    picked = (
      await session.execute(text("INSERT INTO suppliers (company_id, user_id, name) VALUES (:c, :u, 'Handvald AB') RETURNING id"), {"c": company, "u": user.id})
    ).scalar_one()
    ai.result = EXTRACTION_SUCCESS
    item_id = await self.with_document(session, company, user, matched_supplier_id=picked)
    assert (await self.retry(session, company, user, item_id)).status_code == 200
    assert (await item_of(session, item_id))["matched_supplier_id"] == picked

  async def test_marks_the_item_as_error_and_returns_500_when_extraction_throws(
    self, session: AsyncSession, company: UUID, user: User, ai: Ai, storage: Storage
  ) -> None:
    ai.result = RuntimeError("pdfjs blew up")
    item_id = await self.with_document(session, company, user)
    response = await self.retry(session, company, user, item_id)
    assert (response.status_code, body_of(response)["error"]) == (500, "pdfjs blew up")
    row = await item_of(session, item_id)
    assert (row["status"], row["error_message"]) == ("error", "pdfjs blew up")


# ── upload-signed-route.test.ts ──────────────────────────────────────────────────────────────────────────────────

UPLOAD_ID = "33333333-3333-4333-8333-333333333333"
RAW_SIGNED_URL = "https://storage.fortknox.example/documents/company-1/user-1/pending/x.pdf?token=signed"


def create_body(**over: Any) -> dict[str, Any]:
  return {"file_name": "faktura.pdf", "mime_type": "application/pdf", "size_bytes": 6 * 1024 * 1024, **over}


def complete_body(**over: Any) -> dict[str, Any]:
  return {"upload_id": UPLOAD_ID, "file_name": "faktura.pdf", "mime_type": "application/pdf", **over}


class Signed:
  """createPendingDocumentUpload, completePendingDocumentUpload and processArchivedDocument as vi.fn()s."""

  def __init__(self, monkeypatch: pytest.MonkeyPatch) -> None:
    self.create_calls: list[tuple[Any, ...]] = []
    self.complete_calls: list[tuple[Any, ...]] = []
    self.pipeline_calls: list[tuple[Any, ...]] = []
    self.create_error: Exception | None = None
    self.complete_error: Exception | None = None
    self.archived = {"id": UPLOAD_ID, "mime_type": "application/pdf"}
    self.buffer = b"%PDF-1.4\n"
    self.pipeline_result = {"document_id": UPLOAD_ID, "inbox_item_id": "inbox-1", "status": "processing", "extracted_data": None}

    async def create(company_id: Any, user_id: Any, upload_id: str, file_name: str, now: Any = None) -> dict[str, str]:
      self.create_calls.append((company_id, user_id, upload_id, file_name))
      if self.create_error is not None:
        raise self.create_error
      return {"uploadId": UPLOAD_ID, "signedUrl": RAW_SIGNED_URL, "expiresAt": "2026-08-28T12:00:00.000Z"}

    async def complete(_session: Any, *args: Any) -> Any:
      self.complete_calls.append(args)
      if self.complete_error is not None:
        raise self.complete_error
      return document_service.CompletedPendingDocumentUpload(self.archived, self.buffer)

    async def process(_session: Any, *args: Any) -> Any:
      self.pipeline_calls.append(args)
      return self.pipeline_result

    monkeypatch.setattr(document_service, "create_pending_document_upload", create)
    monkeypatch.setattr(document_service, "complete_pending_document_upload", complete)
    monkeypatch.setattr(pipeline, "process_archived_document", process)


@pytest.fixture
def signed(monkeypatch: pytest.MonkeyPatch, quota: Quota) -> Signed:
  return Signed(monkeypatch)


class TestUploadCreate:
  async def create(self, session: AsyncSession, company: UUID, user: User, body: Any) -> Any:
    ctx, _, _ = make_ctx(session, company, user.id)
    return await route("POST", "/upload/create")(make_request("POST", "/upload/create", body), ctx)

  async def test_returns_401_without_a_context(self) -> None:
    assert (await route("POST", "/upload/create")(make_request("POST", "/upload/create", create_body()), None)).status_code == 401

  async def test_returns_400_on_an_invalid_body(self, session: AsyncSession, company: UUID, user: User, signed: Signed) -> None:
    response = await self.create(session, company, user, {"file_name": "", "mime_type": "application/pdf"})
    assert response.status_code == 400
    assert signed.create_calls == []

  async def test_refuses_a_mime_type_the_inbox_does_not_accept(self, session: AsyncSession, company: UUID, user: User, signed: Signed) -> None:
    response = await self.create(session, company, user, create_body(mime_type="text/html"))
    assert response.status_code == 400
    assert body_of(response)["error"]["code"] == "INBOX_UPLOAD_UNSUPPORTED_TYPE"
    assert signed.create_calls == []

  async def test_refuses_a_file_over_the_inbox_ceiling_before_minting_a_url(self, session: AsyncSession, company: UUID, user: User, signed: Signed) -> None:
    response = await self.create(session, company, user, create_body(size_bytes=11 * 1024 * 1024))
    assert response.status_code == 400
    error = body_of(response)["error"]
    assert error["code"] == "INBOX_UPLOAD_TOO_LARGE"
    assert error["message"] == "Filen är för stor. Maxstorlek är 10 MB."
    assert signed.create_calls == []

  async def test_is_rate_limited_like_upload_and_mints_nothing_when_limited(
    self, session: AsyncSession, company: UUID, user: User, signed: Signed, quota: Quota
  ) -> None:
    quota.result = InboxLimitResult(ok=False, retry_after_sec=42, scope="minute")
    response = await self.create(session, company, user, create_body())
    assert response.status_code == 429
    assert response.headers["Retry-After"] == "42"
    assert body_of(response)["error"]["code"] == "RATE_LIMITED"
    assert signed.create_calls == []

  async def test_reserves_a_company_scoped_upload_and_returns_the_raw_signed_url(
    self, session: AsyncSession, company: UUID, user: User, signed: Signed
  ) -> None:
    response = await self.create(session, company, user, create_body())
    assert response.status_code == 200
    company_id, user_id, upload_id, file_name = signed.create_calls[0]
    assert (company_id, user_id, file_name) == (str(company), str(user.id), "faktura.pdf")
    assert UUID(upload_id)
    data = body_of(response)["data"]
    # Never the storage proxy: it buffers the body in a function.
    assert data == {"upload_id": UPLOAD_ID, "upload_url": RAW_SIGNED_URL, "expires_at": "2026-08-28T12:00:00.000Z"}
    assert "/storage/" not in data["upload_url"] or data["upload_url"] == RAW_SIGNED_URL

  async def test_maps_a_reservation_failure_to_the_swedish_registry_copy_never_the_raw_message(
    self, session: AsyncSession, company: UUID, user: User, signed: Signed
  ) -> None:
    signed.create_error = RuntimeError("Failed to create document upload URL: bucket exploded")
    response = await self.create(session, company, user, create_body())
    assert response.status_code == 500
    error = body_of(response)["error"]
    assert (error["code"], error["message"]) == ("INBOX_UPLOAD_FAILED", "Uppladdningen misslyckades. Försök igen.")
    assert "bucket exploded" not in error["message_en"]


class TestUploadComplete:
  async def complete(self, session: AsyncSession, company: UUID, user: User, body: Any) -> Any:
    ctx, _, _ = make_ctx(session, company, user.id)
    return await route("POST", "/upload/complete")(make_request("POST", "/upload/complete", body), ctx)

  async def test_returns_401_without_a_context(self) -> None:
    assert (await route("POST", "/upload/complete")(make_request("POST", "/upload/complete", complete_body()), None)).status_code == 401

  async def test_returns_400_when_upload_id_is_not_a_uuid(self, session: AsyncSession, company: UUID, user: User, signed: Signed) -> None:
    assert (await self.complete(session, company, user, complete_body(upload_id="nope"))).status_code == 400
    assert signed.complete_calls == []

  async def test_refuses_a_mime_type_the_inbox_does_not_accept(self, session: AsyncSession, company: UUID, user: User, signed: Signed) -> None:
    response = await self.complete(session, company, user, complete_body(mime_type="application/zip"))
    assert (response.status_code, body_of(response)["error"]["code"]) == (400, "INBOX_UPLOAD_UNSUPPORTED_TYPE")
    assert signed.complete_calls == []

  async def test_archives_through_the_reservation_and_joins_the_multipart_pipeline(
    self, session: AsyncSession, company: UUID, user: User, signed: Signed, quota: Quota
  ) -> None:
    response = await self.complete(session, company, user, complete_body())
    assert response.status_code == 200
    assert body_of(response)["data"] == signed.pipeline_result
    # The complete step never spends quota: create already did.
    assert quota.calls == []
    assert signed.complete_calls == [
      (
        str(company),
        str(user.id),
        UPLOAD_ID,
        "faktura.pdf",
        "application/pdf",
        None,
        {"extractionOwner": "invoice-inbox", "uploadSource": "file_upload", "dedupeByContent": True},
      )
    ]
    assert signed.pipeline_calls == [
      (
        str(user.id),
        str(company),
        signed.archived,
        {"name": "faktura.pdf", "buffer": signed.buffer, "type": "application/pdf"},
        "upload",
        None,
        None,
        {"deferExtraction": True},
      )
    ]

  async def test_is_idempotent_a_second_complete_returns_the_inbox_item_that_already_exists(
    self, session: AsyncSession, company: UUID, user: User, signed: Signed
  ) -> None:
    supplier = (
      await session.execute(text("INSERT INTO suppliers (company_id, user_id, name) VALUES (:c, :u, 'Sup AB') RETURNING id"), {"c": company, "u": user.id})
    ).scalar_one()
    async with replica(session):
      await session.execute(
        text("""
          INSERT INTO document_attachments (id, user_id, company_id, storage_path, file_name, file_size_bytes, mime_type, sha256_hash)
          VALUES (:id, :u, :c, 'p', 'faktura.pdf', 1, 'application/pdf', :sha)
        """),
        {"id": UPLOAD_ID, "u": user.id, "c": company, "sha": "b" * 64},
      )
      item_id = str(await insert_inbox_item(session, company, user.id, document_id=UUID(UPLOAD_ID), matched_supplier_id=supplier, extraction_skipped=False))
    await session.execute(
      text("UPDATE invoice_inbox_items SET extracted_data = CAST(:d AS jsonb) WHERE id = :id"), {"d": '{"totals": {"total": 125}}', "id": item_id}
    )
    response = await self.complete(session, company, user, complete_body())
    assert response.status_code == 200
    assert body_of(response)["data"] == {
      "document_id": UPLOAD_ID,
      "inbox_item_id": item_id,
      "status": "received",
      "extracted_data": {"totals": {"total": 125}},
      "matched_supplier_id": str(supplier),
      "matched_transaction_id": None,
      "extraction_skipped": False,
      "skip_reason": None,
      "page_count": None,
      "already_completed": True,
    }
    assert signed.complete_calls == [] and signed.pipeline_calls == []

  async def test_maps_a_viewer_role_denial_on_the_document_insert_to_403_in_swedish(
    self, session: AsyncSession, company: UUID, user: User, signed: Signed
  ) -> None:
    signed.complete_error = error_with(
      'Failed to create document record: new row violates row-level security policy for table "document_attachments"', code="42501"
    )
    response = await self.complete(session, company, user, complete_body())
    assert response.status_code == 403
    error = body_of(response)["error"]
    assert error["code"] == "INBOX_UPLOAD_NOT_PERMITTED"
    assert "behörighet" in error["message"]
    assert "row-level" not in error["message"]
    assert signed.pipeline_calls == []

  async def test_maps_an_expired_or_never_written_reservation_to_404_in_swedish(self, session: AsyncSession, company: UUID, user: User, signed: Signed) -> None:
    signed.complete_error = DocumentServiceError(
      "Document upload was not found or has expired. Create a new upload URL and try again.", code="DOCUMENT_UPLOAD_NOT_FOUND"
    )
    response = await self.complete(session, company, user, complete_body())
    assert response.status_code == 404
    error = body_of(response)["error"]
    assert error["code"] == "DOCUMENT_UPLOAD_NOT_FOUND"
    assert "Ladda upp filen igen" in error["message"]

  async def test_answers_400_with_the_document_services_authored_swedish_sentence_on_a_magic_byte_mismatch(
    self, session: AsyncSession, company: UUID, user: User, signed: Signed
  ) -> None:
    verdict = "Filinnehållet matchar inte den angivna filtypen (förväntade application/pdf, hittade image/png)."
    signed.complete_error = DocumentServiceError(verdict, code="DOC_UPLOAD_INVALID_CONTENT", message_sv=verdict)
    response = await self.complete(session, company, user, complete_body())
    assert response.status_code == 400
    error = body_of(response)["error"]
    assert (error["code"], error["message"]) == ("DOC_UPLOAD_INVALID_CONTENT", verdict)
    assert "could not be read" in error["message_en"]
    assert signed.pipeline_calls == []

  async def test_answers_400_with_registry_copy_when_the_put_left_an_empty_object(
    self, session: AsyncSession, company: UUID, user: User, signed: Signed
  ) -> None:
    signed.complete_error = DocumentServiceError("Uploaded file is empty", code="DOC_UPLOAD_EMPTY")
    response = await self.complete(session, company, user, complete_body())
    error = body_of(response)["error"]
    assert (response.status_code, error["code"], error["message"]) == (400, "DOC_UPLOAD_EMPTY", "Filen är tom. Ladda upp filen igen.")

  async def test_replaces_an_internal_english_failure_with_the_registry_copy(self, session: AsyncSession, company: UUID, user: User, signed: Signed) -> None:
    signed.complete_error = RuntimeError("Failed to finalize document upload: move failed")
    response = await self.complete(session, company, user, complete_body())
    error = body_of(response)["error"]
    assert (response.status_code, error["code"], error["message"]) == (500, "INBOX_UPLOAD_FAILED", "Uppladdningen misslyckades. Försök igen.")
    assert "move failed" not in error["message_en"]
