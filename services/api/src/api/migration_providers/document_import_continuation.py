"""Carries on an underlag run its tab left silent, from the cursor the run stopped at (crm#1581). Stub of
src/extensions/general/arcim-migration/lib/document-import-continuation.ts for its cron (PLAN 4.10)."""

from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession

from api.common.port_stub import PortStub


async def run_document_import_continuation(session: AsyncSession, *, deadline: int, hard_deadline: int | None = None) -> dict[str, Any]:
  """runDocumentImportContinuation: carry on every unfinished underlag run the server may take, starting no file after
  `deadline` and cutting a slice at `hard_deadline` (epoch ms). Answers the DocumentImportContinuationResult counts."""
  raise PortStub("src/extensions/general/arcim-migration/lib/document-import-continuation.ts:runDocumentImportContinuation")
