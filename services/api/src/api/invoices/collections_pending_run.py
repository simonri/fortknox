"""The browser's read of the company's pending daily collections run (src/components/collections/collections-run-client.ts), which
ran through supabase-js on the company's rows: the operation as staged and the invoices taken out of it. The browser drops those
from the items (runItems of batch-dialog.ts)."""

from typing import Any, TypedDict
from uuid import UUID

from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession

from api.invoices.collections_batch import COLLECTIONS_BATCH_TYPE
from api.invoices.collections_batch_removals import load_batch_removals
from api.invoices.collections_rows import read_row


class PendingCollectionsRun(TypedDict):
  id: str
  params: Any
  removed_invoice_ids: list[str]


async def load_pending_collections_run(session: AsyncSession, company_id: UUID) -> PendingCollectionsRun | None:
  """At most one run is pending. None when there is none or it cannot be read; removals that cannot be read count as none, as
  the browser's two reads did."""
  try:
    async with session.begin_nested():
      operation = await read_row(
        session,
        "SELECT id, params FROM pending_operations WHERE company_id = :c AND operation_type = :type AND status = 'pending' LIMIT 1",
        c=company_id,
        type=COLLECTIONS_BATCH_TYPE,
      )
  except DBAPIError:
    return None
  if operation is None:
    return None
  try:
    async with session.begin_nested():
      removals = await load_batch_removals(session, company_id, operation["id"])
  except DBAPIError:
    removals = []
  return {"id": str(operation["id"]), "params": operation["params"], "removed_invoice_ids": [str(r["invoice_id"]) for r in removals]}
