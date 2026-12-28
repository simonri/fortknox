"""Port of src/lib/collections/batch-removals.ts: the items an owner or administrator took out of a pending daily collections or
reminder batch (collection_batch_removals, written only by remove_collection_batch_items). Read by the commits and the review
route."""

from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession

from api.invoices.collections_rows import Row, read_rows


async def load_batch_removals(session: AsyncSession, company_id: Any, operation_id: Any) -> list[Row]:
  """{invoice_id, kind, removed_by, removed_at}, every one, in the order they were taken out."""
  return await read_rows(
    session,
    """SELECT invoice_id, kind, removed_by, removed_at FROM collection_batch_removals
       WHERE company_id = CAST(:c AS uuid) AND pending_operation_id = CAST(:o AS uuid) ORDER BY removed_at, id""",
    c=str(company_id),
    o=str(operation_id),
  )
