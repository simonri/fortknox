# ruff: noqa: TRY400 (failures are logged at error with the error attached, as the TS log.error did)
"""Apply an edit to a recurring invoice schedule (port of src/lib/invoices/apply-recurring-schedule-update.ts, ported
early by invoicing.api.02): the header fields first, then a full replace of its items (delete everything, reinsert
the new set with `schedule_id` stamped on).

Each write runs in its own savepoint, as each PostgREST call was its own statement, so BOTH writes are compensated on
failure exactly as in the TS:
  - the items are snapshotted before the delete and reinserted when the insert fails (without that, a rejected insert
    leaves the schedule with ZERO items and every cron run throws "schedule has no items"), and
  - the header fields are snapshotted before the update and rolled back to their previous values.

No destructive write happens once its compensating snapshot is known to be unavailable. `items_restored` /
`header_restored` say whether the schedule is back in its prior state; when either is false the caller tells the user
the schedule may be partially saved.

Tenancy: recurring_invoice_schedule_items has no company_id, so whenever `items` is given the header row is first
read by BOTH id and company_id, and a miss aborts before anything is written.

Shared by the PATCH route (invoices/recurring/{id}) and the update_recurring_schedule commit executor.
"""

from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any, Literal

import structlog
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession

from api.bookkeeping.rows import pg_error_message
from api.invoices.insert_row import insert_rows, update_returning
from api.invoices.recurring_schedule_items import to_recurring_schedule_item_row
from api.invoices.rows import select_one

_module_log = structlog.get_logger("invoices/recurring-schedule-update")

# Server-generated recurring_invoice_schedule_items columns, never re-inserted.
_SERVER_GENERATED_ITEM_COLUMNS = ("id", "created_at")

Stage = Literal["header", "items_delete", "items_insert"]


@dataclass(slots=True)
class ApplyRecurringScheduleUpdateResult:
  ok: bool
  stage: Stage | None = None
  # A DBAPIError, or the PostgrestError-shaped dict {message, details, hint, code} for a failure PostgREST did not raise.
  error: Any = None
  items_restored: bool = True
  header_restored: bool = True


def _as_postgrest_error(message: str, code: str) -> dict[str, Any]:
  return {"name": "PostgrestError", "message": message, "details": "", "hint": "", "code": code}


def error_code(error: Any) -> str | None:
  """`result.error.code`: the SQLSTATE of a database error, or the code of a PostgrestError-shaped dict."""
  if isinstance(error, Mapping):
    return error.get("code")
  orig = getattr(error, "orig", None)
  return getattr(orig, "sqlstate", None) or getattr(getattr(orig, "__cause__", None), "sqlstate", None)


async def apply_recurring_schedule_update(
  session: AsyncSession,
  *,
  schedule_id: str,
  company_id: Any,
  fields: dict[str, Any],
  items: list[Mapping[str, Any]] | None = None,
  log: Any = _module_log,
) -> ApplyRecurringScheduleUpdateResult:
  has_fields = len(fields) > 0
  if not has_fields and items is None:
    return ApplyRecurringScheduleUpdateResult(ok=True)

  # The header read is the ownership proof before the schedule_id-scoped item writes, and the snapshot a later item
  # failure rolls the header back to. select * so every column named in `fields` can be put back.
  header_snapshot: dict[str, Any] | None = None
  if items is not None:
    read_error: Any = None
    data = None
    try:
      async with session.begin_nested():
        data = await select_one(
          session,
          "SELECT * FROM recurring_invoice_schedules WHERE id = CAST(CAST(:id AS text) AS uuid) AND company_id = CAST(:c AS uuid)",
          {"id": schedule_id, "c": str(company_id)},
        )
    except DBAPIError as e:
      read_error = e
    if read_error is not None or data is None:
      log.error(
        "recurring schedule header snapshot unavailable: nothing was written",
        error=repr(read_error) if read_error is not None else None,
        scheduleId=schedule_id,
        companyId=str(company_id),
        fields=list(fields),
      )
      return ApplyRecurringScheduleUpdateResult(
        ok=False, stage="header", error=read_error or _as_postgrest_error("Recurring schedule not found for this company", "PGRST116")
      )
    header_snapshot = data

  header_stamp: str | None = None
  if has_fields:
    try:
      async with session.begin_nested():
        updated = await update_returning(session, "recurring_invoice_schedules", fields, {"id": schedule_id, "company_id": company_id}, "updated_at")
    except DBAPIError as e:
      return ApplyRecurringScheduleUpdateResult(ok=False, stage="header", error=e)
    # Guards the rollback below; None falls back to an unguarded restore.
    header_stamp = updated[0]["updated_at"] if updated else None

  if items is None:
    return ApplyRecurringScheduleUpdateResult(ok=True)

  try:
    async with session.begin_nested():
      snapshot_rows = [
        dict(r)
        for r in (
          await session.execute(
            text("SELECT * FROM recurring_invoice_schedule_items WHERE schedule_id = CAST(CAST(:id AS text) AS uuid) ORDER BY id"), {"id": schedule_id}
          )
        )
        .mappings()
        .all()
      ]
  except DBAPIError as e:
    # Without a snapshot the delete could never be compensated: the items are left alone, only the header is undone.
    snapshot_error = _as_postgrest_error(pg_error_message(e), "RECURRING_ITEMS_SNAPSHOT_FAILED")
    log.error("recurring schedule items snapshot unreadable: items left untouched", error=snapshot_error, scheduleId=schedule_id, companyId=str(company_id))
    header_restored = await _restore_header_fields(session, schedule_id, company_id, fields, header_snapshot, header_stamp, log)
    return ApplyRecurringScheduleUpdateResult(ok=False, stage="items_delete", error=snapshot_error, items_restored=True, header_restored=header_restored)

  try:
    async with session.begin_nested():
      await session.execute(text("DELETE FROM recurring_invoice_schedule_items WHERE schedule_id = CAST(CAST(:id AS text) AS uuid)"), {"id": schedule_id})
  except DBAPIError as e:
    # Nothing was removed, so the items are trivially intact; the header write still has to be undone.
    header_restored = await _restore_header_fields(session, schedule_id, company_id, fields, header_snapshot, header_stamp, log)
    return ApplyRecurringScheduleUpdateResult(ok=False, stage="items_delete", error=e, items_restored=True, header_restored=header_restored)

  item_rows = [to_recurring_schedule_item_row(schedule_id, item, idx) for idx, item in enumerate(items)]
  try:
    async with session.begin_nested():
      await insert_rows(session, "recurring_invoice_schedule_items", item_rows)
  except DBAPIError as insert_error:
    items_restored = False
    if len(snapshot_rows) == 0:
      # Nothing existed before, so the prior (empty) state already holds.
      items_restored = True
    else:
      restore_rows = [{k: v for k, v in row.items() if k not in _SERVER_GENERATED_ITEM_COLUMNS} | {"schedule_id": schedule_id} for row in snapshot_rows]
      try:
        async with session.begin_nested():
          await insert_rows(session, "recurring_invoice_schedule_items", restore_rows)
        items_restored = True
      except DBAPIError as restore_error:
        # The rows are gone and the reinsert was rejected: this log line is the only remaining copy, logged
        # deliberately so support can rebuild the schedule by hand (the logger redacts known PII keys).
        log.error(
          "recurring schedule items restore failed: schedule may be left with no items",
          error=repr(restore_error),
          scheduleId=schedule_id,
          companyId=str(company_id),
          previousItems=[{k: str(v) if v is not None else None for k, v in row.items()} for row in restore_rows],
        )
    header_restored = await _restore_header_fields(session, schedule_id, company_id, fields, header_snapshot, header_stamp, log)
    return ApplyRecurringScheduleUpdateResult(
      ok=False, stage="items_insert", error=insert_error, items_restored=items_restored, header_restored=header_restored
    )

  return ApplyRecurringScheduleUpdateResult(ok=True)


async def _restore_header_fields(
  session: AsyncSession,
  schedule_id: str,
  company_id: Any,
  fields: dict[str, Any],
  snapshot: dict[str, Any] | None,
  header_stamp: str | None,
  log: Any,
) -> bool:
  """Put the header columns named in `fields` back at their snapshot values; whether the header is known to be in
  its pre-edit state."""
  keys = list(fields)
  if not keys:
    return True
  if snapshot is None:
    log.error(
      "recurring schedule header snapshot missing: the field update cannot be rolled back", scheduleId=schedule_id, companyId=str(company_id), fields=keys
    )
    return False
  restore_row = {key: snapshot[key] for key in keys if key in snapshot}
  if len(restore_row) != len(keys):
    log.error(
      "recurring schedule header snapshot incomplete: fields may be left half-saved",
      scheduleId=schedule_id,
      companyId=str(company_id),
      fields=keys,
      snapshotKeys=list(snapshot),
    )
    return False

  # Guard the rollback on the stamp our own update produced: a non-matching stamp means a concurrent writer (the
  # hourly cron, a second edit) landed in between, and its value must win over a stale snapshot.
  where: dict[str, Any] = {"id": schedule_id, "company_id": company_id}
  if header_stamp:
    where["updated_at"] = header_stamp
  error: Any = None
  data: list[dict[str, Any]] = []
  try:
    async with session.begin_nested():
      data = await update_returning(session, "recurring_invoice_schedules", restore_row, where, "id")
  except DBAPIError as e:
    error = e
  if error is not None or len(data) == 0:
    log.error(
      "recurring schedule header rollback did not apply: fields may be left half-saved",
      error=repr(error) if error is not None else None,
      scheduleId=schedule_id,
      companyId=str(company_id),
      headerStamp=header_stamp,
    )
    return False
  return True
