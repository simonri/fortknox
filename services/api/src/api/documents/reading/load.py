"""Load the one reading of a document or an inbox item (src/lib/documents/reading/load.ts, documents.api.05)."""

from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession

from api.common.port_stub import PortStub


async def load_document_reading(session: AsyncSession, company_id: Any, target: dict[str, Any]) -> dict[str, Any]:
  """loadDocumentReading: the DocumentReading (`{document_id, inbox_item_id, fields, door, notes}`) of `target`,
  `{"item": <inbox item row>}` or `{"documentId": <id>}`. Stub (PLAN 4.10): documents.api.05 ports reading/load.ts
  with resolve.ts and assemble.ts; needed by documents.api.04 (bank-match/fit.ts findDocumentRowMismatch)."""
  raise PortStub("src/lib/documents/reading/load.ts:loadDocumentReading")
