"""Document services. Stubs for the parts other modules need before documents is ported (PLAN 4.10)."""

from dataclasses import dataclass, field
from typing import Any
from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncSession

from api.common.port_stub import PortStub


async def create_document_version(
  session: AsyncSession,
  user_id: UUID,
  original_doc_id: UUID,
  storage_path: str,
  file_name: str,
  file_size_bytes: int,
  mime_type: str,
  sha256_hash: str,
) -> UUID:
  """The `create_document_version(...)` RPC (db_objects: documents, python_service): a new current version of a
  document, returning its id. Refuses (sqlstate 42501) a caller without write access to the document's company (a
  viewer, a non-member) and a storage path outside `documents/<company_id>/` (20260902093000)."""
  raise PortStub("function:create_document_version")


async def enqueue_document_job(session: AsyncSession, company_id: str, document_id: str, kind: str) -> bool:
  """Queue one Arkiv job (`kind`: 'read' | 'classify' | 'extract' | 'derive') for a document; False when it already
  had one. Stub (PLAN 4.10), needed by events.api.01 (the document read handler)."""
  raise PortStub("src/lib/documents/jobs/queue.ts:enqueueDocumentJob")


def reader_for_mime(mime_type: str | None) -> str | None:
  """The page reader for a mime type ('pdf_text' | 'office' | 'claude_vision' | 'text' | 'html'), 'structured' for a
  structured archive (XML, JSON) that is never read into pages, None when unknown. Stub (PLAN 4.10), needed by
  events.api.01 (the document read handler)."""
  raise PortStub("src/lib/documents/read/types.ts:readerForMime")


async def relink_documents_to_correction(session: AsyncSession, user_id: UUID | str, from_entry_id: str, to_entry_id: str) -> int:
  """The `relink_documents_to_correction(p_user_id, p_from_entry_id, p_to_entry_id)` RPC (db_objects: documents,
  python_service): move a reversed entry's document_attachments to its posted correction (target.correction_of_id =
  source, both in the user's company) under gnubok.allow_correction_relink, clearing the line link, audited; returns
  the number moved. A refusal raises with the SQL's message. Stub (PLAN 4.10) for bookkeeping.api.02's
  storno_service.correct_entry."""
  raise PortStub("function:relink_documents_to_correction")


def normalize_merchant_name(name: str) -> str:
  """src/lib/documents/core-receipt-matcher.ts normalizeMerchantName: lowercased, special characters (but not Swedish
  letters) removed, the Swedish company suffixes (ab, hb, kb, ek, för, stiftelse) removed, whitespace collapsed and
  trimmed (JS regex semantics: ASCII \\w and \\b, JS \\s). FROZEN: its output is persisted as
  categorization_templates.counterparty_name. Stub (PLAN 4.10) for bookkeeping.api.04's counterparty templates
  (port/documents has it in api.documents.core_receipt_matcher)."""
  raise PortStub("src/lib/documents/core-receipt-matcher.ts:normalizeMerchantName")


def levenshtein_distance(str1: str, str2: str) -> int:
  """src/lib/documents/core-receipt-matcher.ts levenshteinDistance: the edit distance over UTF-16 code units. Stub
  (PLAN 4.10) for bookkeeping.api.04's counterparty templates (port/documents has it in
  api.documents.core_receipt_matcher)."""
  raise PortStub("src/lib/documents/core-receipt-matcher.ts:levenshteinDistance")


# What bookkeeping.api.12's document service (src/lib/core/documents/document-service.ts) needs of documents' modules
# (stubs/bookkeeping.csv). port/documents has them in api.documents.upload_types, deletion and preview.

# src/lib/documents/upload-types.ts OFFICE_DOCUMENT_TYPES and ALLOWED_DOCUMENT_TYPES (value stubs, RULINGS 1; pinned
# by tests/parity/bookkeeping/test_parity_api12.py against the TS).
OFFICE_DOCUMENT_TYPES: tuple[str, ...] = (
  "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
  "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
  "application/vnd.openxmlformats-officedocument.presentationml.presentation",
  "application/msword",
  "application/vnd.ms-excel",
  "application/vnd.ms-powerpoint",
  "application/vnd.oasis.opendocument.text",
  "application/vnd.oasis.opendocument.spreadsheet",
  "application/vnd.oasis.opendocument.presentation",
  "application/rtf",
  "text/rtf",
  "text/csv",
)

ALLOWED_DOCUMENT_TYPES: tuple[str, ...] = (
  "application/pdf",
  "image/jpeg",
  "image/png",
  "image/webp",
  "image/heic",
  "image/heif",
  *OFFICE_DOCUMENT_TYPES,
)


def declared_document_type(file: dict[str, Any]) -> str:
  """src/lib/documents/upload-types.ts declaredDocumentType({name, type}): the declared type, or the one the extension
  implies when the browser declared none, only the generic application/octet-stream, or a CSV alias."""
  raise PortStub("src/lib/documents/upload-types.ts:declaredDocumentType")


@dataclass(frozen=True, slots=True)
class DocumentDeletePins:
  """src/lib/documents/deletion.ts DocumentDeletePins (a type stub): the records that hold a document besides a
  verifikat."""

  supplier_invoice: bool = False
  expense_claim: bool = False
  bank_transaction: bool = False
  # Inbox items carrying it, as their file or as the received Peppol XML: {created_journal_entry_id,
  # created_supplier_invoice_id}.
  inbox_items: list[dict[str, Any]] = field(default_factory=list)


@dataclass(frozen=True, slots=True)
class DocumentDeleteRefusal:
  """src/lib/documents/deletion.ts DocumentDeleteRefusal (a type stub): the block, its registry code and the Swedish
  sentence."""

  block: str
  code: str
  message: str


def can_delete_document(doc: dict[str, Any]) -> bool:
  """src/lib/documents/deletion.ts canDeleteDocument: tied to no verifikat (neither the entry nor a line link)."""
  raise PortStub("src/lib/documents/deletion.ts:canDeleteDocument")


def document_delete_refusal(doc: dict[str, Any], pins: DocumentDeletePins) -> DocumentDeleteRefusal | None:
  """src/lib/documents/deletion.ts documentDeleteRefusal: why the document may not be deleted (a verifikat link
  first, then supplier invoice, utlägg, booked inbox item, bank transaction), or None."""
  raise PortStub("src/lib/documents/deletion.ts:documentDeleteRefusal")


async def read_document_delete_pins(session: AsyncSession, company_id: UUID | str, document_id: UUID | str) -> DocumentDeletePins:
  """src/lib/documents/deletion.ts readDocumentDeletePins: every pin, scoped to the company, the received Peppol XML
  (channel_context->>'peppol_xml_document_id') included. Raises with the SQLSTATE when a pin cannot be read."""
  raise PortStub("src/lib/documents/deletion.ts:readDocumentDeletePins")


# src/lib/documents/deletion.ts DOCUMENT_DELETE_REFUSALS.verifikat.code (value stub, RULINGS 1; pinned by
# test_parity_api12.py): what deleteDocument answers when the retention trigger refuses the row delete.
DOC_DELETE_LINKED_CODE = "DOC_DELETE_LINKED"


def preview_path(company_id: str, document_id: str) -> str:
  """src/lib/documents/preview.ts previewPath: the documents-bucket key of a document's viewer preview."""
  raise PortStub("src/lib/documents/preview.ts:previewPath")
