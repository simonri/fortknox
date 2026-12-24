"""Re-derive the stored run totals a review-step override moves (port of src/lib/salary/refresh-run-totals.ts, ported
early by salary.delta.02).

The calculation writes salary_runs.total_* once; an override written afterwards left them at the calculated values, so
every reader disagreed with the posted verifikat. Gross and vacation accrual cannot be overridden and are left alone.
"""

from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession

from api.common.db_error import db_error
from api.money import from_double
from api.salary.effective_figures import effective_run_totals
from api.salary.rows import attempt, json_rows, update_returning


async def refresh_run_totals(session: AsyncSession, company_id: Any, salary_run_id: str) -> dict[str, Any] | None:
  """The rewritten tax, net, avgifter and employer cost, or None when no run in `review` matched: an approved or booked
  run keeps the totals it was approved with. A database error raises."""
  roster = await attempt(
    session,
    "SELECT sre.id, sre.gross_salary, sre.tax_withheld, sre.tax_withheld_override, sre.net_salary, sre.avgifter_amount, "
    + "sre.avgifter_amount_override, sre.vacation_accrual, sre.vacation_accrual_avgifter, "
    + "(SELECT jsonb_build_object('f_skatt_status', e.f_skatt_status) FROM employees e WHERE e.id = sre.employee_id) AS employee "
    + "FROM salary_run_employees sre WHERE sre.salary_run_id = CAST(CAST(:id AS text) AS uuid) AND sre.company_id = :c ORDER BY sre.id",
    {"id": salary_run_id, "c": company_id},
  )
  if roster.error is not None:
    raise db_error(roster.error)
  totals = effective_run_totals(json_rows(roster))
  values = {
    "total_tax": from_double(totals.total_tax),
    "total_net": from_double(totals.total_net),
    "total_avgifter": from_double(totals.total_avgifter),
    "total_employer_cost": from_double(totals.total_employer_cost),
  }
  updated = await update_returning(session, "salary_runs", values, {"id": salary_run_id, "company_id": company_id, "status": "review"}, returning="id")
  if updated.error is not None:
    raise db_error(updated.error)
  return values if updated.rows else None
