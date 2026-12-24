"""The one step every write to a calculation input takes (src/lib/salary/invalidate-calculation.ts).

Behaving PortStub (PLAN 4.10), needed by purchasing.delta.08 (delete_expense_claim takes a claim's line off a draft
payslip): the TS body for a write that names its run, `{ salaryRunId }`. salary.api.11 owns the file.
"""

from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession

from api.salary.rows import attempt, db_message


async def invalidate_run_calculation(session: AsyncSession, company_id: Any, *, salary_run_id: str) -> dict[str, Any] | None:
  """Clear the calculation of every roster row of the run while it is before approval. None when done; otherwise the
  failure, which stops the caller's write. Call it before the write."""
  cleared = await attempt(
    session,
    "UPDATE salary_run_employees SET calculation_breakdown = NULL WHERE company_id = :c AND salary_run_id IN "
    + "(SELECT id FROM salary_runs WHERE company_id = :c AND id = CAST(CAST(:r AS text) AS uuid) AND status IN ('draft', 'review'))",
    {"c": company_id, "r": salary_run_id},
  )
  if cleared.error is None:
    return None
  return {"ok": False, "code": "INTERNAL_ERROR", "details": {"message": db_message(cleared.error)}}
