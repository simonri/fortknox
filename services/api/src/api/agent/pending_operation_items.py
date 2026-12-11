"""Taking items out of a pending daily batch: the remove_collection_batch_items RPC (migration
20261012030600_collection_daily_batch.sql, head definition in 20261027130000_invoicer_company_role.sql, which leaves
invoicers out; db_objects: platform, python_service; called by the PATCH of src/app/api/pending-operations/[id]/items
and read back by src/lib/collections/batch-removals.ts).

Stub (PLAN 4.10), needed by platform.tests.05 (tests/integrity/test_pg_collection_daily_batch.py); agent.api.15 ports
it with the pending-operations items route.
"""

from typing import Any, TypedDict
from uuid import UUID

from api.common.port_stub import PortStub


class BatchItemsRemoval(TypedDict):
  removed: int
  remaining: int


async def remove_collection_batch_items(session: Any, operation_id: UUID, invoice_ids: list[UUID]) -> BatchItemsRemoval:
  """Take the listed invoices out of a pending collections_daily_batch or reminder_daily_batch as the session's
  user: one collection_batch_removals row per item taken out (an id outside the batch or already removed is
  skipped), the staged params untouched, and one audit_log row naming what this call removed. Refuses, with the
  SQL's code first in the message, COLLECTION_BATCH_NOT_FOUND (no such batch, or the user is not a member other
  than an invoicer), COLLECTION_BATCH_ADMIN_ONLY, COLLECTION_BATCH_NOT_PENDING and COLLECTION_BATCH_EMPTY (the last
  item may not go)."""
  raise PortStub(
    "supabase/migrations/20261027130000_invoicer_company_role.sql:remove_collection_batch_items",
  )
