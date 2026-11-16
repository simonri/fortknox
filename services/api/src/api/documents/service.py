"""Document services. Stubs for the parts other modules need before documents is ported (PLAN 4.10)."""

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
