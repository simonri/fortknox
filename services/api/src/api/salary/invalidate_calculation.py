"""The one step every write to a calculation input takes (src/lib/salary/invalidate-calculation.ts).

Behaving PortStub (PLAN 4.10), needed by purchasing.delta.08 (delete_expense_claim takes a claim's line off a draft
payslip) and purchasing.delta.09 (push_mileage_to_salary_run): the TS body for a write that names its run,
`{ salaryRunId }`, or one payslip, `{ salaryRunEmployeeId }`. salary.api.11 owns the file.
"""

from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession

from api.salary.rows import attempt, db_message


async def invalidate_run_calculation(
  session: AsyncSession, company_id: Any, *, salary_run_id: str | None = None, salary_run_employee_id: str | None = None
) -> dict[str, Any] | None:
  """Clear the calculation of every roster row of the run, or of the one payslip, while it is before approval. None when
  done; otherwise the failure, which stops the caller's write. Call it before the write."""
  if salary_run_id is None and salary_run_employee_id is None:
    raise ValueError("invalidate_run_calculation needs a target")
  runs = "SELECT id FROM salary_runs WHERE company_id = :c AND status IN ('draft', 'review')"
  params: dict[str, Any] = {"c": company_id}
  if salary_run_id is not None:
    runs += " AND id = CAST(CAST(:r AS text) AS uuid)"
    params["r"] = str(salary_run_id)
  clear = f"UPDATE salary_run_employees SET calculation_breakdown = NULL WHERE company_id = :c AND salary_run_id IN ({runs})"
  if salary_run_employee_id is not None:
    clear += " AND id = CAST(CAST(:sre AS text) AS uuid)"
    params["sre"] = str(salary_run_employee_id)
  cleared = await attempt(session, clear, params)
  if cleared.error is None:
    return None
  return {"ok": False, "code": "INTERNAL_ERROR", "details": {"message": db_message(cleared.error)}}
