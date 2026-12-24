"""approved -> paid: record that a salary run's net pay has gone out (port of src/lib/salary/mark-paid.ts).

One implementation behind the dashboard's POST /salary/runs/{id}/paid, the v1 verb POST /salary-runs/{id}/mark-paid and
the MCP tool gnubok_mark_salary_run_paid (lib/operations/salary-run-structure.ts). It initiates no payment and posts no verifikat: booking does that, and the
book step walks an approved run through paid by itself (api.salary.book_run), so marking paid first is only needed
when the payment should be on record before the run is booked. paid_at is the server clock, never a caller-supplied
date, so the audit trail says when it was recorded. No event: the verifikat event fires from the book step.

A payment date that has not come yet needs confirm_payment_date_ahead (payout_date.payment_date_ahead_refusal, crm#1216):
the step says the salary left the bank, and Bokför then posts it as paid out on that date.

A dry run reads and checks and writes nothing (it is also the MCP staging preview). Outcomes are the TS objects as
dicts: `{ok: True, data: {id, status, paid_at}}`, `{ok: True, dryRun: True, preview}`,
`{ok: False, code: 'SALARY_RUN_NOT_FOUND'}`, `{ok: False, code: 'SALARY_RUN_MARK_PAID_NOT_APPROVED', details}` or
`{ok: False, code: 'UNKNOWN_ERROR', error}` with the raw database error.
"""

from datetime import UTC, datetime
from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession

from api.salary.payout_date import payment_date_ahead_refusal
from api.salary.rows import json_rows, select_rows, update_returning

PREVIEW_NOTE = "Records that the salaries were paid. Nothing is booked and no payment is made."


def _now_iso() -> str:
  """`new Date().toISOString()`."""
  now = datetime.now(UTC)
  return now.strftime("%Y-%m-%dT%H:%M:%S.") + f"{now.microsecond // 1000:03d}Z"


async def mark_salary_run_paid(
  session: AsyncSession, *, company_id: Any, salary_run_id: str, dry_run: bool = False, confirm_payment_date_ahead: bool = False
) -> dict[str, Any]:
  found = await select_rows(
    session, "salary_runs", {"company_id": company_id, "id": salary_run_id}, columns="id, status, period_year, period_month, payment_date, total_net"
  )
  if found.error is not None:
    return {"ok": False, "code": "UNKNOWN_ERROR", "error": found.error}
  if not found.rows:
    return {"ok": False, "code": "SALARY_RUN_NOT_FOUND"}

  run = json_rows(found)[0]
  if run["status"] != "approved":
    return {"ok": False, "code": "SALARY_RUN_MARK_PAID_NOT_APPROVED", "details": {"current_status": run["status"]}}

  ahead = payment_date_ahead_refusal(run, confirm_payment_date_ahead)
  if ahead:
    return ahead

  if dry_run:
    return {
      "ok": True,
      "dryRun": True,
      "preview": {
        "salary_run_id": salary_run_id,
        "would_advance_status_from": "approved",
        "would_advance_status_to": "paid",
        "period_year": run["period_year"],
        "period_month": run["period_month"],
        "payment_date": run["payment_date"],
        "total_net": run["total_net"],
        "note": PREVIEW_NOTE,
      },
    }

  # The status filter makes a concurrent transition a zero-row update instead of overwriting whatever the run moved
  # on to.
  updated = await update_returning(
    session,
    "salary_runs",
    {"status": "paid", "paid_at": _now_iso()},
    {"company_id": company_id, "id": salary_run_id, "status": "approved"},
    returning="id, status, paid_at",
  )
  if updated.error is not None:
    return {"ok": False, "code": "UNKNOWN_ERROR", "error": updated.error}
  if not updated.rows:
    return {"ok": False, "code": "SALARY_RUN_MARK_PAID_NOT_APPROVED", "details": {"reason": "race"}}
  return {"ok": True, "data": json_rows(updated)[0]}
