from dataclasses import dataclass

from api.companies.scoping import unscoped
from api.models.documents import DocumentAttachment
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession


@dataclass(frozen=True, slots=True)
class DocumentRow:
  mime_type: str | None
  file_name: str | None


async def find_document_by_storage_path(session: AsyncSession, storage_path: str) -> DocumentRow | None:
  """The document row behind an object key. Read across companies on purpose: the caller has already proven access to
  exactly this object with its signed token, and the row adds nothing they could not read from the bytes."""
  async with unscoped(reason="storage proxy: the signed token already proves access to this object"):
    row = (
      await session.execute(select(DocumentAttachment.mime_type, DocumentAttachment.file_name).where(DocumentAttachment.storage_path == storage_path).limit(1))
    ).first()
  return DocumentRow(mime_type=row.mime_type, file_name=row.file_name) if row else None
