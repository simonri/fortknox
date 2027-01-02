"""Taking items out of a pending daily batch: the remove_collection_batch_items RPC (migration 20261012030600_collection_daily_batch.sql, head
definition in 20261027130000_invoicer_company_role.sql, which leaves invoicers out), called by PATCH /pending-operations/{id}/items and read
back by api.invoices.collections_batch_removals."""

import json
from typing import Any, Final, TypedDict
from uuid import UUID

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from api.agent.daily_batches import DAILY_BATCH_TYPES
from api.companies.permissions import user_is_company_admin
from api.invoices.reminders_batch import REMINDER_BATCH_TYPE


class BatchItemsRemoval(TypedDict):
  removed: int
  remaining: int


class BatchItemsRefused(Exception):
  """The removal is refused and nothing was taken out; `code` is a registered error code."""

  def __init__(self, code: str, why: str) -> None:
    super().__init__(f"{code}: {why}")
    self.code = code


_BATCH: Final = text("""
  SELECT op.id, op.company_id, op.operation_type, op.status, jsonb_array_length(coalesce(op.params->'items', '[]')) AS total,
         app.current_user_id() AS user_id,
         EXISTS (SELECT 1 FROM company_members cm WHERE cm.company_id = op.company_id AND cm.user_id = app.current_user_id() AND cm.role <> 'invoicer')
           AS is_member
    FROM pending_operations op
   WHERE op.id = CAST(:id AS uuid) AND op.operation_type = ANY(:types)
     FOR UPDATE
""")
# Only what this call took out: not ids outside the batch, and not items an earlier call already removed.
_REMOVE: Final = text("""
  INSERT INTO collection_batch_removals (company_id, pending_operation_id, invoice_id, kind, removed_by)
  SELECT DISTINCT op.company_id, op.id, CAST(item->>'invoice_id' AS uuid), item->>'kind', app.current_user_id()
    FROM pending_operations op, jsonb_array_elements(coalesce(op.params->'items', '[]')) AS item
   WHERE op.id = :id AND CAST(item->>'invoice_id' AS uuid) = ANY(CAST(:invoice_ids AS uuid[]))
  ON CONFLICT ON CONSTRAINT collection_batch_removals_once DO NOTHING
  RETURNING invoice_id
""")
_REMAINING: Final = text("""
  SELECT count(*) FROM pending_operations op, jsonb_array_elements(coalesce(op.params->'items', '[]')) AS item
   WHERE op.id = :id AND NOT EXISTS (
     SELECT 1 FROM collection_batch_removals r
      WHERE r.pending_operation_id = op.id AND r.invoice_id = CAST(item->>'invoice_id' AS uuid) AND r.kind = item->>'kind')
""")
_AUDIT: Final = text("""
  INSERT INTO audit_log (user_id, company_id, action, table_name, record_id, actor_id, old_state, new_state, description, actor_type, actor_label)
  VALUES (:user, :company, 'UPDATE', 'pending_operations', :id, :user, CAST(:old AS jsonb), CAST(:new AS jsonb), :description,
          coalesce(app.actor_type(), 'user'), app.actor_label())
""")


async def remove_collection_batch_items(session: AsyncSession, operation_id: UUID | str, invoice_ids: list[UUID] | list[str]) -> BatchItemsRemoval:
  """Take the listed invoices out of a pending daily batch as the session's user: one collection_batch_removals row per item taken out (an id
  outside the batch or already removed is skipped), the staged params untouched, and one audit_log row naming what this call removed. Raises
  BatchItemsRefused, with the SQL's code: COLLECTION_BATCH_NOT_FOUND (no such batch, or the user is not a member other than an invoicer),
  COLLECTION_BATCH_ADMIN_ONLY, COLLECTION_BATCH_NOT_PENDING and COLLECTION_BATCH_EMPTY (the last item may not go)."""
  async with session.begin_nested():
    op = (await session.execute(_BATCH, {"id": str(operation_id), "types": list(DAILY_BATCH_TYPES)})).one_or_none()
    if op is None or not op.is_member:
      raise BatchItemsRefused("COLLECTION_BATCH_NOT_FOUND", "no such daily batch")
    if not await user_is_company_admin(session, op.company_id):
      raise BatchItemsRefused("COLLECTION_BATCH_ADMIN_ONLY", "only an owner or administrator changes the batch")
    if op.status != "pending":
      raise BatchItemsRefused("COLLECTION_BATCH_NOT_PENDING", "the batch is already decided")

    taken = (await session.execute(_REMOVE, {"id": op.id, "invoice_ids": [str(invoice_id) for invoice_id in invoice_ids]})).scalars().all()
    remaining = (await session.execute(_REMAINING, {"id": op.id})).scalar_one()
    if remaining == 0 and op.total > 0:
      raise BatchItemsRefused("COLLECTION_BATCH_EMPTY", "at least one item must remain")

    if taken:
      await session.execute(_AUDIT, _audit_values(op, [str(invoice_id) for invoice_id in taken], remaining))
  return {"removed": len(taken), "remaining": remaining}


def _audit_values(op: Any, taken: list[str], remaining: int) -> dict[str, Any]:
  batch = "reminder" if op.operation_type == REMINDER_BATCH_TYPE else "collections"
  state = {"operation_type": op.operation_type, "remaining": remaining}
  return {
    "id": op.id,
    "company": op.company_id,
    "user": op.user_id,
    "old": json.dumps({**state, "remaining": remaining + len(taken)}),
    "new": json.dumps({**state, "removed_invoice_ids": sorted(set(taken))}),
    "description": f"Removed {len(taken)} item(s) from a {batch} batch",
  }
