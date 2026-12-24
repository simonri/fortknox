"""A draft run row's base pay: the monthly salary it starts from and its Grundlön/Timlön display line (port of
src/lib/salary/base-salary-line.ts, ported early by salary.delta.02)."""

from collections.abc import Mapping
from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession

from api.salary.line_item_roles import base_salary_line_type, payslip_line_flags
from api.salary.rows import attempt, insert_returning, update_returning

_BASE_LINE_TYPES = ("monthly_salary", "hourly_salary")


def run_monthly_salary_for(employee: Mapping[str, Any]) -> Any:
  """The employee's monthly salary for monthly pay, none for hourly pay: a figure still stored from before a switch to
  timlön is never priced and only showed up as the run's "Månadslön" (crm#1337)."""
  return (employee.get("monthly_salary") or 0) if employee["salary_type"] == "monthly" else 0


async def refresh_run_employee_salary_type(
  session: AsyncSession,
  *,
  company_id: Any,
  salary_run_employee_id: str,
  salary_type: str,
  monthly_salary: Any,
  amount: Any,
  quantity: Any,
  unit_price: Any,
) -> Any:
  """Bring a DRAFT run row in line with the employee's current pay type: swap the base display line, then rewrite the
  snapshot (pay type and monthly salary). The caller prices the new line. Answers the database error, or None.

  The order leaves a state the next call repairs: the new line is inserted only when missing, the old one deleted only
  after the new exists, and the snapshot written last."""
  line_type = base_salary_line_type(salary_type)
  scope = {"s": salary_run_employee_id, "c": company_id}
  where = "salary_run_employee_id = CAST(CAST(:s AS text) AS uuid) AND company_id = :c"
  existing = await attempt(session, f"SELECT item_type FROM salary_line_items WHERE {where} AND item_type = ANY(:t)", {**scope, "t": list(_BASE_LINE_TYPES)})
  if existing.error is not None:
    return existing.error
  if not any(li["item_type"] == line_type for li in existing.rows):
    inserted = await insert_returning(
      session,
      "salary_line_items",
      {
        "salary_run_employee_id": salary_run_employee_id,
        "company_id": str(company_id),
        "item_type": line_type,
        "description": "Grundlön" if salary_type == "monthly" else "Timlön",
        "quantity": quantity,
        "unit_price": unit_price,
        "amount": amount,
        **payslip_line_flags(line_type),
        "account_number": None,
        "sort_order": 0,
      },
      returning="id",
    )
    if inserted.error is not None:
      return inserted.error
  stale = [t for t in _BASE_LINE_TYPES if t != line_type]
  deleted = await attempt(session, f"DELETE FROM salary_line_items WHERE {where} AND item_type = ANY(:t)", {**scope, "t": stale})
  if deleted.error is not None:
    return deleted.error
  snapshot = await update_returning(
    session,
    "salary_run_employees",
    {"salary_type": salary_type, "monthly_salary": monthly_salary},
    {"id": salary_run_employee_id, "company_id": company_id},
    returning="id",
  )
  return snapshot.error
