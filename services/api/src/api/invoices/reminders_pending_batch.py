"""The company's pending daily reminder batch (src/lib/reminders/pending-batch.ts), read the one way the Att göra count
(reminder_batch_ready) and the row that opens its dialog both use: at most one batch is pending, and its items are the staged
ones less those a person took out (collection_batch_removals rows of kind 'reminder'). Never reads event_log."""

from collections.abc import Collection, Mapping
from typing import Any, Literal, TypedDict
from uuid import UUID

from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession

from api.invoices.collections_rows import failure_text, read_row, read_rows
from api.invoices.reminders_batch import REMINDER_BATCH_ITEM_KIND, REMINDER_BATCH_TYPE


class PendingReminderBatch(TypedDict):
  id: str
  # The items still in the batch, as staged.
  items: list[dict[str, Any]]


class PendingReminderBatchFound(TypedDict):
  ok: Literal[True]
  batch: PendingReminderBatch | None


class PendingReminderBatchUnread(TypedDict):
  ok: Literal[False]
  error: dict[str, str]


type PendingReminderBatchRead = PendingReminderBatchFound | PendingReminderBatchUnread


def reminder_run_items(params: Any, removed_invoice_ids: Collection[str] = ()) -> list[dict[str, Any]]:
  """reminderRunItems (batch-dialog.ts): the batch's items from a pending operation's params, less the ones taken out; [] when they
  cannot be read."""
  items = params.get("items") if isinstance(params, Mapping) else None
  return [
    item
    for item in (items if isinstance(items, list) else [])
    if isinstance(item, dict) and isinstance(item.get("invoice_id"), str) and item["invoice_id"] not in removed_invoice_ids
  ]


async def _read(session: AsyncSession, company_id: UUID) -> PendingReminderBatch | None:
  operation = await read_row(
    session,
    """SELECT id, params FROM pending_operations WHERE company_id = :c AND operation_type = :type AND status = 'pending'
       ORDER BY created_at DESC LIMIT 1""",
    c=company_id,
    type=REMINDER_BATCH_TYPE,
  )
  if operation is None:
    return None
  # Nothing staged: nothing to take out either.
  if not reminder_run_items(operation["params"]):
    return {"id": operation["id"], "items": []}
  removals = await read_rows(
    session,
    """SELECT invoice_id FROM collection_batch_removals
       WHERE company_id = :c AND pending_operation_id = CAST(:o AS uuid) AND kind = :kind""",
    c=company_id,
    o=operation["id"],
    kind=REMINDER_BATCH_ITEM_KIND,
  )
  return {"id": operation["id"], "items": reminder_run_items(operation["params"], {r["invoice_id"] for r in removals})}


async def read_pending_reminder_batch(session: AsyncSession, company_id: UUID) -> PendingReminderBatchRead:
  """readPendingReminderBatch. Without the removals the batch cannot be counted: a wrong number is worse than none, so a failed
  read answers the error."""
  try:
    async with session.begin_nested():
      return {"ok": True, "batch": await _read(session, company_id)}
  except DBAPIError as error:
    return {"ok": False, "error": {"message": failure_text(error)}}
