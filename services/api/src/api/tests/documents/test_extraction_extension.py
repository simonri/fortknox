"""Port of src/extensions/general/document-extraction/__tests__/handler.test.ts (17 cases).

The handler runs on the test's session (the ExtensionContext the registry hands it). The stamps and the persisted
result are read back from document_attachments. The invoice inbox's extractInvoiceFields and fetchOwnCompanyIdentity
(purchasing), the entitlement check, the AI status, the documents bucket, the supplier match and the bank check are
replaced as the TS mocked them; the mirror and the Underlag items are real rows.
"""

from dataclasses import dataclass, field
from typing import Any
from uuid import UUID, uuid4

import pytest
from api.agent import service as agent
from api.bookkeeping import documents_bucket
from api.bookkeeping.documents_bucket import StoredBlob
from api.documents import extraction_extension as ext
from api.events.types import DocumentUploaded
from api.supplier_invoices import service as purchasing
from api.suppliers import match as supplier_match
from api.tests.documents.conftest import insert_doc, row
from api.tests.documents.test_document_collection_routes import inbox_item
from api.tests.fixtures.pg import Seeded
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio


@dataclass
class World:
  configured: bool = True
  entitled: bool = True
  extract_result: dict[str, Any] = field(
    default_factory=lambda: {
      "data": {"supplier": {"name": "Elgiganten"}},
      "rawText": '{"supplier":{"name":"Elgiganten"}}',
      "model": "eu.anthropic.claude-sonnet-5",
    }
  )
  extract_calls: list[dict[str, Any]] = field(default_factory=list)
  capability_calls: int = 0
  download_error: str | None = None
  downloads: list[str] = field(default_factory=list)
  extract_raises: Exception | None = None
  supplier_id: str | None = None
  supplier_calls: list[Any] = field(default_factory=list)
  bank_checks: list[str] = field(default_factory=list)


@dataclass(frozen=True)
class _Status:
  configured: bool


@dataclass(frozen=True)
class _Ctx:
  session: AsyncSession


@pytest.fixture
def world(monkeypatch: pytest.MonkeyPatch) -> World:
  w = World()

  async def extract(**kwargs: Any) -> dict[str, Any]:
    w.extract_calls.append(kwargs)
    if w.extract_raises is not None:
      raise w.extract_raises
    return w.extract_result

  async def identity(_session: Any, _company_id: str) -> dict[str, Any]:
    return {"orgNumber": None, "name": None}

  async def capability(_session: Any, _company_id: Any, _capability: str) -> bool:
    w.capability_calls += 1
    return w.entitled

  class Bucket:
    async def download(self, path: str) -> tuple[Any, str | None]:
      w.downloads.append(path)
      return (None, w.download_error) if w.download_error else (StoredBlob(b"%PDF-1.4", "application/pdf"), None)

  async def supplier(_session: Any, company_id: Any, identity: Any) -> str | None:
    w.supplier_calls.append((str(company_id), identity))
    return w.supplier_id

  async def bank_check(_session: Any, _company_id: Any, item_id: Any, _log: Any = None) -> None:
    w.bank_checks.append(str(item_id))

  monkeypatch.setattr(purchasing, "extract_invoice_fields", extract)
  monkeypatch.setattr(purchasing, "fetch_own_company_identity", identity)
  monkeypatch.setattr(ext, "has_capability", capability)
  monkeypatch.setattr(ext, "get_ai_status", lambda: _Status(w.configured))
  monkeypatch.setattr(documents_bucket, "documents_bucket", Bucket)
  monkeypatch.setattr(supplier_match, "match_supplier_id", supplier)
  monkeypatch.setattr(agent, "propose_bank_match_for_inbox_item", bank_check)
  return w


def payload(seeded: Seeded, document: dict[str, Any], **extra: Any) -> DocumentUploaded:
  return DocumentUploaded(document=document, user_id=str(seeded.user_id), company_id=str(seeded.company_id), **extra)


async def uploaded(session: AsyncSession, seeded: Seeded, **columns: Any) -> tuple[UUID, dict[str, Any]]:
  doc = await insert_doc(session, seeded, **{"file_name": "kvitto.pdf", "mime_type": "application/pdf", "upload_source": "file_upload", **columns})
  found = await row(session, "SELECT * FROM document_attachments WHERE id = :d", d=doc)
  assert found is not None
  return doc, {
    k: (str(v) if isinstance(v, UUID) else v) for k, v in found.items() if k in ("id", "company_id", "file_name", "mime_type", "storage_path", "upload_source")
  }


async def stamp(session: AsyncSession, doc: UUID) -> dict[str, Any]:
  found = await row(session, "SELECT extracted_at, extraction_model, extracted_data FROM document_attachments WHERE id = :d", d=doc)
  assert found is not None
  return found


async def handle(session: AsyncSession, event: DocumentUploaded) -> None:
  await ext.handle_document_uploaded(event, _Ctx(session))  # type: ignore[arg-type]


class TestDocumentExtractionHandler:
  async def test_stamps_and_skips_when_the_uploader_opted_out(self, session: AsyncSession, seeded: Seeded, world: World) -> None:
    doc, document = await uploaded(session, seeded)
    await handle(session, payload(seeded, document, extraction_owner="none"))
    assert world.extract_calls == []
    assert (await stamp(session, doc))["extraction_model"] == "skipped:opted_out"

  async def test_yields_entirely_when_the_inbox_owns_extraction(self, session: AsyncSession, seeded: Seeded, world: World) -> None:
    doc, document = await uploaded(session, seeded)
    await handle(session, payload(seeded, document, extraction_owner="invoice-inbox"))
    assert world.extract_calls == []
    assert (await stamp(session, doc))["extracted_at"] is None

  async def test_stamps_unsupported_types_from_the_payload_without_reading_the_row(self, session: AsyncSession, seeded: Seeded, world: World) -> None:
    doc, document = await uploaded(session, seeded, mime_type="application/json")
    await handle(session, payload(seeded, document))
    assert (await stamp(session, doc))["extraction_model"] == "skipped:unsupported_mime"
    assert world.extract_calls == []

  async def test_stamps_system_generated_documents_instead_of_extracting_them(self, session: AsyncSession, seeded: Seeded, world: World) -> None:
    doc, document = await uploaded(session, seeded, upload_source="system")
    await handle(session, payload(seeded, document))
    assert (await stamp(session, doc))["extraction_model"] == "skipped:system_generated"
    assert world.extract_calls == []

  async def test_does_nothing_for_a_row_that_was_already_attempted(self, session: AsyncSession, seeded: Seeded, world: World) -> None:
    doc, document = await uploaded(session, seeded, extracted_at="2026-08-20T00:00:00Z", extraction_model="earlier")
    await handle(session, payload(seeded, document))
    assert (await stamp(session, doc))["extraction_model"] == "earlier"
    assert world.extract_calls == []

  async def test_stamps_ai_unconfigured_when_the_deployment_has_no_ai(self, session: AsyncSession, seeded: Seeded, world: World) -> None:
    world.configured = False
    doc, document = await uploaded(session, seeded)
    await handle(session, payload(seeded, document))
    assert (await stamp(session, doc))["extraction_model"] == "skipped:ai_unconfigured"
    assert world.capability_calls == 0
    assert world.extract_calls == []

  async def test_stamps_no_ai_entitlement_for_companies_without_the_ai_capability(self, session: AsyncSession, seeded: Seeded, world: World) -> None:
    world.entitled = False
    doc, document = await uploaded(session, seeded)
    await handle(session, payload(seeded, document))
    assert (await stamp(session, doc))["extraction_model"] == "skipped:no_ai_entitlement"
    assert world.extract_calls == []

  async def test_stamps_a_storage_download_failure(self, session: AsyncSession, seeded: Seeded, world: World) -> None:
    world.download_error = "boom"
    doc, document = await uploaded(session, seeded)
    await handle(session, payload(seeded, document))
    assert (await stamp(session, doc))["extraction_model"] == "failed:storage_download"
    assert world.extract_calls == []

  async def test_reads_no_file_whose_key_is_not_inside_the_company_and_stamps_it_a_download_failure(
    self, session: AsyncSession, seeded: Seeded, world: World
  ) -> None:
    doc, document = await uploaded(session, seeded, storage_path=f"documents/{uuid4()}/user-9/p.pdf")
    await handle(session, payload(seeded, document))
    assert world.downloads == []
    assert (await stamp(session, doc))["extraction_model"] == "failed:storage_download"
    assert world.extract_calls == []

  async def test_persists_the_result_with_the_model_that_answered(self, session: AsyncSession, seeded: Seeded, world: World) -> None:
    doc, document = await uploaded(session, seeded)
    await handle(session, payload(seeded, document))
    assert (world.extract_calls[0]["mime_type"], world.extract_calls[0]["file_name"]) == ("application/pdf", "kvitto.pdf")
    stamped = await stamp(session, doc)
    assert (stamped["extracted_data"], stamped["extraction_model"]) == ({"supplier": {"name": "Elgiganten"}}, "eu.anthropic.claude-sonnet-5")
    assert stamped["extracted_at"] is not None

  async def test_stamps_the_skip_reason_the_extractor_reports(self, session: AsyncSession, seeded: Seeded, world: World) -> None:
    world.extract_result = {"data": {}, "rawText": None, "skipped": "pdf_rasterizer_missing"}
    doc, document = await uploaded(session, seeded)
    await handle(session, payload(seeded, document))
    assert (await stamp(session, doc))["extraction_model"] == "skipped:pdf_rasterizer_missing"

  async def test_stamps_failed_no_raw_text_when_the_model_call_produced_nothing_parseable(self, session: AsyncSession, seeded: Seeded, world: World) -> None:
    world.extract_result = {"data": {}, "rawText": None}
    doc, document = await uploaded(session, seeded)
    await handle(session, payload(seeded, document))
    assert (await stamp(session, doc))["extraction_model"] == "failed:no_raw_text"

  async def test_stamps_failed_exception_when_the_extraction_raises_then_raises_to_the_event_bus(
    self, session: AsyncSession, seeded: Seeded, world: World
  ) -> None:
    # Nothing retries it.
    world.extract_raises = RuntimeError("pdfjs blew up")
    doc, document = await uploaded(session, seeded)
    with pytest.raises(RuntimeError, match="pdfjs blew up"):
      await handle(session, payload(seeded, document))
    assert (await stamp(session, doc))["extraction_model"] == "failed:exception"

  async def test_is_registered_on_document_uploaded_through_the_integrations_loader(self) -> None:
    from api.integrations.loader import FIRST_PARTY_ENTRY_POINTS

    assert FIRST_PARTY_ENTRY_POINTS["document-extraction"] == "api.documents.extraction_extension:document_extraction_extension"
    [registration] = ext.document_extraction_extension.event_handlers or []
    assert registration.event_type == "document.uploaded"


class TestTheUnderlagItemQueuedBeforeTheReadingLanded:
  """PH 101: a receipt dropped into Dokument is queued in Underlag by Arkiv seconds before this reading lands; the item
  used to stay unread."""

  async def test_gets_the_reading_the_supplier_match_and_a_bank_check(self, session: AsyncSession, seeded: Seeded, world: World) -> None:
    supplier = await row(
      session,
      "INSERT INTO suppliers (company_id, user_id, name) VALUES (:c, :u, 'Elgiganten') RETURNING id",
      c=seeded.company_id,
      u=seeded.user_id,
    )
    assert supplier is not None
    world.supplier_id = str(supplier["id"])
    doc, document = await uploaded(session, seeded, doc_type="receipt")
    item = await inbox_item(session, seeded, doc)
    await handle(session, payload(seeded, document))
    filled = await row(session, "SELECT extracted_data, extraction_skipped, matched_supplier_id FROM invoice_inbox_items WHERE id = :i", i=item)
    assert filled == {"extracted_data": {"supplier": {"name": "Elgiganten"}}, "extraction_skipped": False, "matched_supplier_id": supplier["id"]}
    assert world.supplier_calls == [(str(seeded.company_id), {"name": "Elgiganten"})]
    assert world.bank_checks == [str(item)]
    assert (await stamp(session, doc))["extraction_model"] == "eu.anthropic.claude-sonnet-5"

  async def test_leaves_the_queue_alone_when_nothing_is_waiting_no_supplier_lookup_no_bank_check(
    self, session: AsyncSession, seeded: Seeded, world: World
  ) -> None:
    doc, document = await uploaded(session, seeded)
    taken = await inbox_item(session, seeded, doc, extracted_data={"supplier": {"name": "Någon"}})
    await handle(session, payload(seeded, document))
    assert (await row(session, "SELECT extracted_data FROM invoice_inbox_items WHERE id = :i", i=taken)) == {"extracted_data": {"supplier": {"name": "Någon"}}}
    assert (world.supplier_calls, world.bank_checks) == ([], [])

  async def test_carries_nothing_when_no_reading_came_back(self, session: AsyncSession, seeded: Seeded, world: World) -> None:
    world.extract_result = {"data": {}, "rawText": None, "skipped": "pdf_rasterizer_missing"}
    doc, document = await uploaded(session, seeded)
    item = await inbox_item(session, seeded, doc)
    await handle(session, payload(seeded, document))
    assert (await row(session, "SELECT extracted_data FROM invoice_inbox_items WHERE id = :i", i=item)) == {"extracted_data": None}

  async def test_keeps_the_reading_stamped_on_the_document_when_the_carry_fails(
    self, session: AsyncSession, seeded: Seeded, world: World, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    async def boom(*_: Any, **__: Any) -> list[str]:
      raise RuntimeError("queued item select failed: boom")

    monkeypatch.setattr(ext, "carry_reading_to_queued_items", boom)
    doc, document = await uploaded(session, seeded)
    await handle(session, payload(seeded, document))
    assert (await stamp(session, doc))["extraction_model"] == "eu.anthropic.claude-sonnet-5"
    assert world.bank_checks == []
