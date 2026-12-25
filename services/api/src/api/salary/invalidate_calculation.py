"""The one step every write to a calculation input takes (port of src/lib/salary/invalidate-calculation.ts, ported early
by salary.delta.01).

A calculated roster row carries calculation_breakdown, the proof that the engine ran against the current inputs
(api.salary.calculation_state). Approval and booking refuse a row without one, so clearing it is what stops figures the
engine did not produce for today's inputs. Not a database trigger: the calculation itself writes the same tables.

The write clears before it writes: if the write then fails the run only needs one calculation more, while the other
order can leave a changed input under a run that still reads current.

Only a run before approval is touched (PRE_APPROVAL_STATUSES); an approved or booked run keeps what it was calculated
with. Left out on purpose: the review step's overrides, the company's calculation conventions and net rounding, and the
payroll config and tax tables.
"""

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Any
from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncSession

from api.accounts.ops import attempt, db_message
from api.bookkeeping.rows import pg_row
from api.common.dates import add_days_iso
from api.common.zod import safe_parse
from api.salary.calculation_policy import SalaryCalculationPolicySchema
from api.salary.calculation_state import PRE_APPROVAL_STATUSES
from api.salary.deviation_period import run_deviation_window


@dataclass(frozen=True, slots=True)
class AbsenceDays:
  """One employee's days in the absence register, ISO dates inclusive."""

  from_: str
  to: str


@dataclass(frozen=True, slots=True)
class WorkedDays:
  """One employee's days in the worked-hours register, ISO dates inclusive."""

  from_: str
  to: str


# How far past the window the calendar convention reads absence.
_ABSENCE_CONTEXT_DAYS = 31


def _failure(message: str) -> dict[str, Any]:
  return {"ok": False, "code": "INTERNAL_ERROR", "details": {"message": message}}


def _run_reads_days(run: Mapping[str, Any], days: AbsenceDays | WorkedDays | None) -> bool:
  """Whether the run reads the days, the way run_calculation does. Worked days come from the deviation window alone, and
  so do later absence days. Earlier absence reaches a run: sick days decide the sjuklöneperiod and the karensavdrag, VAB
  and parental days the 120-date cap. So does the month after the window under the convention that measures an episode
  there."""
  if days is None:
    return True
  window = run_deviation_window(dict(run))
  if isinstance(days, WorkedDays):
    return days.from_ <= window.end and days.to >= window.start
  params = run["calculation_params"]
  stored = params.get("salary_calculation_policy") if isinstance(params, dict) else None
  policy = safe_parse(SalaryCalculationPolicySchema, {} if stored is None else stored)
  reads_ahead = policy.success and policy.data.long_leave == "calendar_after_five_workdays" and policy.data.leave_context == "all_registered"
  return days.from_ <= (add_days_iso(window.end, _ABSENCE_CONTEXT_DAYS) if reads_ahead else window.end)


async def invalidate_run_calculation(
  session: AsyncSession,
  company_id: Any,
  *,
  salary_run_id: str | None = None,
  salary_run_employee_id: str | None = None,
  employee_id: str | UUID | Sequence[str] | None = None,
  days: AbsenceDays | WorkedDays | None = None,
  salary_run_ids: Sequence[str] | None = None,
  every_run: bool = False,
) -> dict[str, Any] | None:
  """Clear the calculation of every roster row the write reaches. None when done; otherwise the failure, shaped for the
  caller's own result, which stops the write. Call it after the validation and the dry-run branch, before the write.

  Which rows (the TS CalculationInputWrite): `salary_run_id` the run itself (its payment date or roster);
  `salary_run_employee_id` one payslip; `employee_id` one employee on every run, or several; with `days`, the runs that
  read those register days; with `salary_run_ids`, the runs their late days are carried to; `every_run` every run of
  the company (a shift premium rule)."""
  if not (every_run or salary_run_id or salary_run_employee_id or employee_id is not None):
    raise ValueError("invalidate_run_calculation needs a target")
  if salary_run_ids is not None and not salary_run_ids:
    return None
  sql = (
    "SELECT id, period_year, period_month, deviation_period_start, deviation_period_end, calculation_params FROM salary_runs "
    + "WHERE company_id = :c AND status = ANY(CAST(:statuses AS text[]))"
  )
  params: dict[str, Any] = {"c": company_id, "statuses": list(PRE_APPROVAL_STATUSES)}
  if salary_run_id is not None:
    sql += " AND id = CAST(CAST(:r AS text) AS uuid)"
    params["r"] = str(salary_run_id)
  if salary_run_ids is not None:
    sql += " AND id = ANY(CAST(CAST(:rs AS text[]) AS uuid[]))"
    params["rs"] = [str(r) for r in salary_run_ids]
  runs = await attempt(session, sql, params)
  if runs.error is not None:
    return _failure(db_message(runs.error))
  run_ids = [run["id"] for run in map(pg_row, runs.rows) if _run_reads_days(run, days)]
  if not run_ids:
    return None

  clear = "UPDATE salary_run_employees SET calculation_breakdown = NULL WHERE company_id = :c AND salary_run_id = ANY(CAST(CAST(:rs AS text[]) AS uuid[]))"
  bound: dict[str, Any] = {"c": company_id, "rs": run_ids}
  if salary_run_employee_id is not None:
    clear += " AND id = CAST(CAST(:sre AS text) AS uuid)"
    bound["sre"] = str(salary_run_employee_id)
  if employee_id is not None:
    clear += " AND employee_id = ANY(CAST(CAST(:es AS text[]) AS uuid[]))"
    bound["es"] = [str(employee_id)] if isinstance(employee_id, str | UUID) else [str(e) for e in employee_id]
  cleared = await attempt(session, clear, bound)
  return _failure(db_message(cleared.error)) if cleared.error is not None else None


# The employees columns the calculation reads (run_calculation, `emp.`). Everything else on the card, a bank account or
# an address, leaves the figures as they are.
CALCULATION_EMPLOYEE_COLUMNS = (
  "employment_type",
  "salary_type",
  "monthly_salary",
  "hourly_rate",
  "employment_degree",
  "employment_start",
  "employment_end",
  "hours_per_week",
  "workdays_per_week",
  "personnummer",
  "f_skatt_status",
  "is_sidoinkomst",
  "tax_table_number",
  "tax_column",
  "jamkning_percentage",
  "jamkning_valid_from",
  "jamkning_valid_to",
  "extra_tax_amount",
  "extra_tax_percentage",
  "vacation_rule",
  "vacation_days_per_year",
  "vacation_pay_rate",
  "semestertillagg_rate",
  "vaxa_stod_eligible",
  "vaxa_stod_start",
  "vaxa_stod_end",
)


def changes_calculation_input(stored: Mapping[str, Any], writes: Mapping[str, Any]) -> bool:
  """True when the write changes a column the calculation reads: a form saves every field, changed or not."""
  return any(column in writes and writes[column] != stored.get(column) for column in CALCULATION_EMPLOYEE_COLUMNS)
