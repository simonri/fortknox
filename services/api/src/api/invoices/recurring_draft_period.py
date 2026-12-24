"""src/lib/invoices/recurring-draft-period.ts (ported early by invoicing.delta.08): a recurring schedule moves its
period_start one interval on when it spawns a draft. A draft removed before it was issued billed nothing, so the
schedule's period goes back to the one that draft covered (crm#1285); without this the next run skips it for good.

Only the schedule's LATEST spawn moves the period back: the schedule is found through last_invoice_id, which every run
overwrites. The caller reads the schedule with the invoice, before the removal, because deleting the invoice nulls
last_invoice_id (ON DELETE SET NULL). next_run_date is left alone: it is the cadence, not what is billed.
"""

from collections.abc import Mapping
from datetime import date
from typing import Any, Literal

import structlog
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession

from api.bookkeeping.rows import pg_error_message
from api.invoices.recurring_placeholders import previous_period_start

log = structlog.get_logger("invoices/recurring-draft-period")


async def spawning_schedule_of(session: AsyncSession, company_id: Any, invoice_id: str) -> dict[str, Any] | None:
  """spawningScheduleOf over the invoice's `recurring_invoice_schedules!last_invoice_id` embed: the schedule whose
  latest run made this draft {id, period_start, interval_months}, or None."""
  row = (
    (
      await session.execute(
        text("""
          SELECT id::text AS id, period_start, interval_months FROM recurring_invoice_schedules
           WHERE last_invoice_id = CAST(:i AS uuid) AND company_id = CAST(:c AS uuid) LIMIT 1
        """),
        {"i": invoice_id, "c": str(company_id)},
      )
    )
    .mappings()
    .first()
  )
  return None if row is None else dict(row)


async def restore_schedule_period_for_removed_draft(
  session: AsyncSession, *, company_id: Any, invoice_id: str, schedule: Mapping[str, Any], outcome: Literal["deleted", "cancelled"]
) -> bool:
  """Step the schedule's period back after its latest draft was removed unsent. Compare-and-set on the period_start read
  with the invoice, so a run that spawned again in between is left as it is. Best effort: the removal already happened,
  so a failure is logged and reported as False, never raised. `outcome`: 'deleted' nulled last_invoice_id through the
  FK, 'cancelled' kept it."""
  period_start: date | None = schedule["period_start"]
  if not period_start:
    return False
  interval_months = schedule["interval_months"] if schedule["interval_months"] is not None else 1
  restored = previous_period_start(period_start.isoformat(), interval_months)
  gate = "last_invoice_id IS NULL" if outcome == "deleted" else "last_invoice_id = CAST(:i AS uuid)"
  params: dict[str, Any] = {"restored": date.fromisoformat(restored), "id": schedule["id"], "c": str(company_id), "seen": period_start}
  if outcome == "cancelled":
    params["i"] = invoice_id
  try:
    async with session.begin_nested():
      moved = (
        await session.execute(
          text(f"""
            UPDATE recurring_invoice_schedules SET period_start = :restored
             WHERE id = CAST(:id AS uuid) AND company_id = CAST(:c AS uuid) AND period_start = :seen AND {gate} RETURNING id
          """),
          params,
        )
      ).all()
  except DBAPIError as e:
    log.error(  # noqa: TRY400 (logged at error with the message attached, as the TS)
      "recurring schedule period not restored after its draft was removed", error=pg_error_message(e), scheduleId=schedule["id"], invoiceId=invoice_id
    )
    return False
  return len(moved) > 0
