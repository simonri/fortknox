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
