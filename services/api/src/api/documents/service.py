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
