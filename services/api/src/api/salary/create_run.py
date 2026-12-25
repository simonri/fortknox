"""Create a draft salary run seeded with every active employee (port of src/lib/salary/create-run.ts, ported early by
salary.api.02, at f55bc8614 since salary.delta.03), shared by the dashboard route, v1 and the MCP tool.

The fan-out is several statements, not one RPC, so on a mid-loop failure the parent run is deleted again: the FK
cascade (salary_run_employees -> salary_runs, salary_line_items -> salary_run_employees) removes any children already
inserted. The avvikelseperiod is resolved here (explicit dates win, else the company setting) and refused when it
overlaps another live run, so every creation path gets the same guard (SalaryDeviationPeriodError). The series
follows resolve_salary_run_series and salary_run.created is emitted here, so every door books into the same series and
fires the same event.
"""

from dataclasses import dataclass
from datetime import date, timedelta
from typing import Any

import structlog
from sqlalchemy.ext.asyncio import AsyncSession

from api.bookkeeping.voucher_series_resolver import resolve_default_series_for_source
from api.common.port_stub import PortStub
from api.events.bus import event_bus
from api.events.types import SalaryRunCreated, event
from api.salary.base_salary_line import run_monthly_salary_for
from api.salary.deviation_period import DateWindow, assert_no_deviation_overlap, resolve_deviation_window_for_new_run
from api.salary.line_item_roles import base_salary_line_type, payslip_line_flags
from api.salary.rows import attempt, db_message, insert_returning, json_row, json_rows, sqlstate
from api.salary.work_schedule import degree_adjusted_monthly_salary

UNIQUE_VIOLATION = "23505"

log = structlog.get_logger("salary/create-run")


@dataclass(frozen=True, slots=True)
class CreateSalaryRunResult:
  run: dict[str, Any]
  employee_count: int
  # The avvikelseperiod snapshotted on the run (absence and worked days are read from it).
  deviation_window: DateWindow


class SalaryRunExistsError(Exception):
  """The period already has a non-corrected run. Carries its id and status so every caller can point the user at it
  instead of at a bare conflict."""

  def __init__(self, existing_id: str | None, existing_status: str | None) -> None:
    super().__init__(
      f"Salary run already exists for this period (id {existing_id}, status {existing_status if existing_status is not None else 'unknown'})"
      if existing_id
      else "Salary run already exists for this period"
    )
    self.name = "SalaryRunExistsError"
    self.existing_id = existing_id
    self.existing_status = existing_status


def _period_end(year: int, month: int) -> str:
  """The last day of the month (Date.UTC(year, month, 0))."""
  first_of_next = date(year + month // 12, month % 12 + 1, 1)
  return (first_of_next - timedelta(days=1)).isoformat()


async def resolve_salary_run_series(session: AsyncSession, company_id: Any, explicit: str | None = None) -> str:
  """The verifikationsserie a new run books into: the caller's letter, else the company's own salary series
  (default_voucher_series_per_source_type.salary_payment, the map the systemdokumentation publishes; 'A' for a company
  without one). A failed settings read raises: guessing 'A' would book into the wrong series."""
  if explicit:
    return explicit
  result = await attempt(session, "SELECT default_voucher_series_per_source_type FROM company_settings WHERE company_id = :c", {"c": company_id})
  if result.error is not None:
    raise RuntimeError(f"Failed to load voucher series settings: {db_message(result.error)}")
  return resolve_default_series_for_source(json_row(result.rows[0]) if result.rows else None, "salary_payment")


async def create_salary_run_with_employees(
  session: AsyncSession,
  company_id: Any,
  user_id: Any,
  *,
  period_year: int,
  period_month: int,
  payment_date: str,
  voucher_series: str | None = None,
  notes: str | None = None,
  deviation_period_start: str | None = None,
  deviation_period_end: str | None = None,
  seed_employees: bool = True,
) -> CreateSalaryRunResult:
  """Explicit avvikelseperiod dates come both or neither; omitted, the company setting decides. `seed_employees` False
  leaves the roster empty: v1 documents an empty run that the caller fills itself."""
  resolved = await resolve_deviation_window_for_new_run(
    session,
    company_id,
    period_year=period_year,
    period_month=period_month,
    explicit_start=deviation_period_start,
    explicit_end=deviation_period_end,
  )
  window = resolved.window
  await assert_no_deviation_overlap(session, company_id, window)
  series = await resolve_salary_run_series(session, company_id, voucher_series)

  values: dict[str, Any] = {
    "company_id": str(company_id),
    "user_id": str(user_id),
    "period_year": period_year,
    "period_month": period_month,
    "payment_date": payment_date,
    "deviation_period_start": window.start,
    "deviation_period_end": window.end,
    "voucher_series": series,
  }
  if notes:
    values["notes"] = notes
  created = await insert_returning(session, "salary_runs", values)
  if created.error is not None or not created.rows:
    if created.error is not None and sqlstate(created.error) == UNIQUE_VIOLATION:
      # The partial unique index (status != 'corrected') allows one live run per period: name it.
      existing = await attempt(
        session,
        "SELECT id, status FROM salary_runs WHERE company_id = :c AND period_year = :y AND period_month = :m AND status <> 'corrected' LIMIT 1",
        {"c": company_id, "y": period_year, "m": period_month},
      )
      row = existing.rows[0] if existing.error is None and existing.rows else None
      raise SalaryRunExistsError(str(row["id"]) if row else None, row["status"] if row else None)
    raise RuntimeError(db_message(created.error) if created.error is not None else "Failed to create salary run")
  run = json_row(created.rows[0])

  try:
    employees: list[dict[str, Any]] = []
    if seed_employees:
      employees_result = await attempt(session, "SELECT * FROM employees WHERE company_id = :c AND is_active = true", {"c": company_id})
      employees = json_rows(employees_result) if employees_result.error is None else []

    # Pay period bounds (inclusive): an employment that does not overlap the run is skipped. employment_start is
    # NOT NULL; employment_end is NULL for an ongoing employment.
    period_start = f"{period_year}-{period_month:02d}-01"
    period_end = _period_end(period_year, period_month)
    eligible = [
      emp
      for emp in employees
      if not (emp.get("employment_start") and emp["employment_start"] > period_end) and not (emp.get("employment_end") and emp["employment_end"] < period_start)
    ]

    for emp in eligible:
      monthly = emp.get("salary_type") == "monthly"
      base_amount = degree_adjusted_monthly_salary(emp.get("monthly_salary"), emp.get("employment_degree")) if monthly else 0
      sre = await insert_returning(
        session,
        "salary_run_employees",
        {
          "salary_run_id": run["id"],
          "employee_id": emp["id"],
          "company_id": str(company_id),
          "employment_degree": emp.get("employment_degree"),
          "monthly_salary": run_monthly_salary_for(emp),
          "salary_type": emp.get("salary_type"),
          "tax_table_number": emp.get("tax_table_number"),
          "tax_column": emp.get("tax_column"),
        },
      )
      if sre.error is not None or not sre.rows:
        raise RuntimeError(f"Failed to add employee {emp['id']}: {db_message(sre.error) if sre.error is not None else 'unknown error'}")

      item_type = base_salary_line_type(emp["salary_type"])
      line = await insert_returning(
        session,
        "salary_line_items",
        {
          "salary_run_employee_id": str(sre.rows[0]["id"]),
          "company_id": str(company_id),
          "item_type": item_type,
          "description": "Grundlön" if monthly else "Timlön",
          "amount": base_amount,
          **payslip_line_flags(item_type),
          "account_number": None,
          "sort_order": 0,
        },
        returning="id",
      )
      if line.error is not None:
        raise RuntimeError(f"Failed to add base line for employee {emp['id']}: {db_message(line.error)}")
  except Exception:
    # Compensating delete: never leave a half-populated run behind (the cascade removes its children).
    await attempt(session, "DELETE FROM salary_runs WHERE id = CAST(CAST(:id AS text) AS uuid) AND company_id = :c", {"id": run["id"], "c": company_id})
    raise

  # The run exists: a failed emit must not undo it (the bus logs handler failures itself; this guards the emit call).
  try:
    await event_bus.emit(
      event(SalaryRunCreated(salary_run_id=run["id"], period_year=period_year, period_month=period_month, user_id=str(user_id), company_id=str(company_id))),
      session=session,
    )
  except PortStub:
    raise
  except Exception as err:
    log.warning("salary_run.created emit failed", error=str(err))
  return CreateSalaryRunResult(run=run, employee_count=len(eligible), deviation_window=window)
