# ruff: noqa: E501 (the operations' prose, verbatim)
"""Employee payroll setup over MCP (port of src/lib/operations/salary-employee-setup.ts): the standing data a salary run reads for each
employee, and removing an employee who has left.

- employees.worked-days.*: hours per date (tidrapport) for hourly staff and OB
- employees.benefits.*: förmåner, a standing monthly förmånsvärde per row
- employees.recurring-lines.*: standing payslip deductions (bruttolöneavdrag, fackavgift) and text rows
- employees.delete: soft delete, is_active turns false and the row is kept

MCP only: the v1 doors are hand-written routes under /api/v1/companies/{companyId}/employees/{id}/..., whose contract differs (bare arrays,
filters in the query string). Both run the services in api.salary, which hold every rule; nothing here computes an amount.
"""

from collections.abc import Mapping
from dataclasses import replace
from typing import Annotated, Any, Literal

from pydantic import Field

from api.common.api_schemas.salary import (
  CreateEmployeeBenefitSchema,
  CreateEmployeeRecurringLineSchema,
  RecurringLineItemTypeSchema,
  UpdateEmployeeBenefitSchema,
  UpdateEmployeeRecurringLineSchema,
)
from api.common.zod import OMIT, RefineCtx, ZBool, ZInt, ZMoney, ZNumber, ZodModel, ZString, uuid, zod_refine
from api.operations.types import Fields, Operation, OperationContext, OperationDocs, OperationMcpBinding, OperationOutcome, OperationStage, fixed_title
from api.salary.employee_benefits import (
  EmployeeBenefitResourceSchema,
  create_employee_benefit,
  delete_employee_benefit,
  list_employee_benefits,
  to_employee_benefit_preview_resource,
  to_employee_benefit_resource,
  update_employee_benefit,
)
from api.salary.employee_recurring_lines import (
  create_employee_recurring_line,
  delete_employee_recurring_line,
  list_employee_recurring_lines,
  update_employee_recurring_line,
)
from api.salary.employee_soft_delete import soft_delete_employee
from api.salary.register_locks import register_refusal_message_sv
from api.salary.worked_days import (
  WORKED_DAYS_RANGE_MAX_DAYS,
  ApiWorkedDaysRangeSchema,
  ApiWorkedDaysUpsertSchema,
  delete_worked_days_range,
  list_worked_days,
  to_worked_day_resource,
  upsert_worked_days,
  worked_days_range_span,
)

type _Uuid = Annotated[ZString, uuid()]

_EMPLOYEE_ID = "The employee id (employees.id), from gnubok_list_employees."
_BENEFIT_ID = "The benefit id (employee_benefit_id), from gnubok_list_employee_benefits."
_RECURRING_LINE_ID = "The recurring line id (employee_recurring_line_id), from gnubok_list_employee_recurring_lines."


class EmployeeInput(ZodModel):
  employee_id: _Uuid = Field(description=_EMPLOYEE_ID)


class WorkedDaysRangeInput(ApiWorkedDaysRangeSchema):
  employee_id: _Uuid = Field(description=_EMPLOYEE_ID)


class WorkedDaysRangeListInput(WorkedDaysRangeInput):
  @zod_refine
  def _bounded(self) -> None:
    """The same cap as the v1 GET: the bounded range is the page."""
    ctx = RefineCtx()
    if self.from_ <= self.to:
      span = worked_days_range_span(self.from_, self.to)
      if span is None or span > WORKED_DAYS_RANGE_MAX_DAYS:
        ctx.add(f"Range may span at most {WORKED_DAYS_RANGE_MAX_DAYS} days.", ["to"])
    ctx.done()


class WorkedDaysUpsertInput(ApiWorkedDaysUpsertSchema):
  employee_id: _Uuid = Field(description=_EMPLOYEE_ID)


class ListBenefitsInput(EmployeeInput):
  active: ZBool = Field(OMIT, description="true: only active rows; false: only inactive rows. Omit for both.")


class AddBenefitInput(CreateEmployeeBenefitSchema):
  employee_id: _Uuid = Field(description=_EMPLOYEE_ID)


class UpdateBenefitInput(UpdateEmployeeBenefitSchema):
  employee_id: _Uuid = Field(description=_EMPLOYEE_ID)
  employee_benefit_id: _Uuid = Field(description=_BENEFIT_ID)

  @zod_refine
  def _changes_something(self) -> None:
    ctx = RefineCtx()
    if not self.model_fields_set - {"employee_id", "employee_benefit_id"}:
      ctx.add("At least one field must be supplied for update.")
    ctx.done()


class BenefitInput(EmployeeInput):
  employee_benefit_id: _Uuid = Field(description=_BENEFIT_ID)


class ListRecurringLinesInput(EmployeeInput):
  active: ZBool = Field(OMIT, description="true: active lines only; false: deactivated lines only. Omit for every line.")


class AddRecurringLineInput(CreateEmployeeRecurringLineSchema):
  employee_id: _Uuid = Field(description=_EMPLOYEE_ID)


class UpdateRecurringLineInput(UpdateEmployeeRecurringLineSchema):
  employee_id: _Uuid = Field(description=_EMPLOYEE_ID)
  employee_recurring_line_id: _Uuid = Field(description=_RECURRING_LINE_ID)

  @zod_refine
  def _changes_something(self) -> None:
    ctx = RefineCtx()
    if not self.model_fields_set - {"employee_id", "employee_recurring_line_id"}:
      ctx.add("At least one updatable field is required.")
    ctx.done()


class RecurringLineInput(EmployeeInput):
  employee_recurring_line_id: _Uuid = Field(description=_RECURRING_LINE_ID)


class WorkedDayOutput(ZodModel):
  salary_worked_day_id: _Uuid
  work_date: ZString
  hours: ZNumber
  start_time: ZString | None = Field(description="Shift start (HH:MM:SS); null prices the day as 08:00-17:00.")
  end_time: ZString | None
  notes: ZString | None
  carried_to_run_id: ZString | None = Field(
    description="The later salary run that pays these hours (a late day), or null: the run whose deviation window holds the date."
  )
  created_at: ZString
  updated_at: ZString


class WorkedDaysOutput(ZodModel):
  employee_id: _Uuid
  from_: ZString = Field(alias="from")
  to: ZString
  worked_days: list[WorkedDayOutput]


class WorkedDaysUpsertedOutput(ZodModel):
  employee_id: _Uuid
  count: ZInt
  worked_days: list[WorkedDayOutput]


class WorkedDaysDeletedOutput(ZodModel):
  employee_id: _Uuid
  from_: ZString = Field(alias="from")
  to: ZString
  deleted_count: ZInt


class BenefitsOutput(ZodModel):
  employee_id: _Uuid
  benefits: list[EmployeeBenefitResourceSchema]


class EmployeeBenefitOutput(EmployeeBenefitResourceSchema):
  employee_id: _Uuid


class BenefitRemovedOutput(ZodModel):
  employee_id: _Uuid
  employee_benefit_id: _Uuid
  deleted: ZBool
  deactivated: ZBool = Field(description="True when a payslip line derives from the benefit: kept and switched off instead.")


class RecurringLineOutput(ZodModel):
  employee_recurring_line_id: _Uuid
  item_type: RecurringLineItemTypeSchema
  description: ZString
  amount: ZMoney = Field(description="SEK: negative on a deduction, 0 on a text row (item_type text).")
  account_number: ZString | None = Field(description="BAS account for the derived payslip row, as a string; null lets the engine map the item type.")
  benefit_type: ZString | None
  valid_from: ZString
  valid_to: ZString | None
  is_active: ZBool
  metadata: dict[ZString, Any]
  created_at: ZString
  updated_at: ZString


class RecurringLinesOutput(ZodModel):
  employee_id: _Uuid
  recurring_lines: list[RecurringLineOutput]


class EmployeeRecurringLineOutput(RecurringLineOutput):
  employee_id: _Uuid


class RecurringLineRemovedOutput(ZodModel):
  employee_id: _Uuid
  employee_recurring_line_id: _Uuid
  deleted: ZBool
  deactivated: ZBool = Field(description="True when a salary run already derived from the line: kept and switched off instead.")


class EmployeeRemovedOutput(ZodModel):
  employee_id: _Uuid
  is_active: Literal[False]
  changed: ZBool = Field(description="False when the employee was already inactive and nothing was written.")


def _data(data: Fields, *, created: bool = False) -> OperationOutcome:
  return OperationOutcome(ok=True, data=data, created=created)


def _preview(preview: Fields) -> OperationOutcome:
  return OperationOutcome(ok=True, dry_run=True, preview=preview)


def _failed(result: Mapping[str, Any], code: str | None = None) -> OperationOutcome:
  """A service failure, its code and details unchanged. MCP shows an error's message, not its details, so a sentence the service wrote for
  the caller becomes the message, and a register lock names the run that holds the dates. Raw database text is never shown."""
  code = code or result["code"]
  details = result.get("details")
  return OperationOutcome(ok=False, code=code, details=details, message_sv=_failure_message(code, details))


def _failure_message(code: str, details: Mapping[str, Any] | None) -> str | None:
  if not details:
    return None
  refusal = register_refusal_message_sv(code, details, "api")
  if refusal:
    return refusal
  if code != "VALIDATION_ERROR":
    return None
  issues = details.get("issues")
  issue = (issues[0] if issues else {}) if isinstance(issues, list) else details
  field, message = issue.get("field"), issue.get("message")
  return f"{field}: {message}" if isinstance(field, str) and isinstance(message, str) else None


# Worked days (tidrapport)

# Codes of the service with no registry entry of their own, mapped as the v1 route maps them. The 24h cap is a trigger shared with absence.
_WORKED_DAYS_REGISTRY_CODE = {"WORKED_HOURS_CONFLICT": "ABSENCE_HOURS_CONFLICT", "WORKED_DAYS_RANGE_TOO_LARGE": "VALIDATION_ERROR"}


def _worked_days_failed(result: Mapping[str, Any]) -> OperationOutcome:
  failure = _failed(result, _WORKED_DAYS_REGISTRY_CODE.get(result["code"]))
  if result["code"] != "WORKED_HOURS_CONFLICT":
    return failure
  # The registry sentence speaks of absence only; worked hours count too.
  return replace(failure, message_sv="Arbetade timmar och frånvaro får tillsammans vara högst 24 timmar per dag.")


def _date_span(from_: str, to: str) -> str:
  return from_ if from_ == to else f"{from_} till {to}"


def _worked_days_title(input_: Fields, _preview: Fields | None = None) -> str:
  dates = sorted(day["work_date"] for day in input_["days"])
  count = "1 dag" if len(dates) == 1 else f"{len(dates)} dagar"
  return f"Registrera arbetade timmar ({count}, {_date_span(dates[0], dates[-1])})"


async def _list_days(ctx: OperationContext, input_: Fields, /, *, dry_run: bool) -> OperationOutcome:
  employee_id, from_, to = input_["employee_id"], input_["from"], input_["to"]
  result = await list_worked_days(ctx.session, company_id=ctx.company_id, employee_id=employee_id, from_=from_, to=to)
  if not result["ok"]:
    return _worked_days_failed(result)
  return _data({"employee_id": employee_id, "from": from_, "to": to, "worked_days": [to_worked_day_resource(row) for row in result["data"]]})


async def _upsert_days(ctx: OperationContext, input_: Fields, /, *, dry_run: bool) -> OperationOutcome:
  employee_id = input_["employee_id"]
  result = await upsert_worked_days(
    ctx.session,
    company_id=ctx.company_id,
    employee_id=employee_id,
    days=[{key: day.get(key) for key in ("work_date", "hours", "start_time", "end_time", "notes")} for day in input_["days"]],
    carried_to_run_id=input_.get("carried_to_run_id"),
    dry_run=dry_run,
  )
  if not result["ok"]:
    return _worked_days_failed(result)
  count, days = result["data"]["count"], result["data"]["days"]
  if dry_run:
    dates = sorted(day["work_date"] for day in days)
    return _preview(
      {
        "employee_id": employee_id,
        "count": count,
        "from": dates[0] if dates else None,
        "to": dates[-1] if dates else None,
        "days": days,
        "note": "A date already registered is overwritten; an omitted start_time, end_time or notes clears the stored value.",
      }
    )
  return _data({"employee_id": employee_id, "count": count, "worked_days": [to_worked_day_resource(row) for row in days]})


async def _delete_days(ctx: OperationContext, input_: Fields, /, *, dry_run: bool) -> OperationOutcome:
  employee_id, from_, to = input_["employee_id"], input_["from"], input_["to"]
  result = await delete_worked_days_range(ctx.session, company_id=ctx.company_id, employee_id=employee_id, from_=from_, to=to, dry_run=dry_run)
  if not result["ok"]:
    return _worked_days_failed(result)
  count, range_ = result["data"]["deleted_count"], {"employee_id": employee_id, "from": from_, "to": to}
  return _preview({**range_, "would_delete_count": count}) if dry_run else _data({**range_, "deleted_count": count})


# Benefits (förmåner)


async def _list_benefits(ctx: OperationContext, input_: Fields, /, *, dry_run: bool) -> OperationOutcome:
  employee_id = input_["employee_id"]
  result = await list_employee_benefits(ctx.session, company_id=ctx.company_id, employee_id=employee_id, active=input_.get("active"))
  if not result["ok"]:
    return _failed(result)
  return _data({"employee_id": employee_id, "benefits": [to_employee_benefit_resource(row) for row in result["data"]]})


async def _create_benefit(ctx: OperationContext, input_: Fields, /, *, dry_run: bool) -> OperationOutcome:
  body = dict(input_)
  employee_id = body.pop("employee_id")
  result = await create_employee_benefit(ctx.session, company_id=ctx.company_id, employee_id=employee_id, user_id=ctx.user_id, body=body, dry_run=dry_run)
  if not result["ok"]:
    return _failed(result)
  written = result["data"]
  if not written["committed"]:
    return _preview({"employee_id": employee_id, **to_employee_benefit_preview_resource(written["preview"])})
  return _data({"employee_id": employee_id, **to_employee_benefit_resource(written["row"])}, created=True)


async def _update_benefit(ctx: OperationContext, input_: Fields, /, *, dry_run: bool) -> OperationOutcome:
  patch = dict(input_)
  employee_id, benefit_id = patch.pop("employee_id"), patch.pop("employee_benefit_id")
  result = await update_employee_benefit(ctx.session, company_id=ctx.company_id, employee_id=employee_id, benefit_id=benefit_id, patch=patch, dry_run=dry_run)
  if not result["ok"]:
    return _failed(result)
  written = result["data"]
  if not written["committed"]:
    return _preview({"employee_id": employee_id, **to_employee_benefit_resource(written["preview"])})
  return _data({"employee_id": employee_id, **to_employee_benefit_resource(written["row"])})


async def _delete_benefit(ctx: OperationContext, input_: Fields, /, *, dry_run: bool) -> OperationOutcome:
  employee_id, benefit_id = input_["employee_id"], input_["employee_benefit_id"]
  result = await delete_employee_benefit(ctx.session, company_id=ctx.company_id, employee_id=employee_id, benefit_id=benefit_id, dry_run=dry_run)
  if not result["ok"]:
    return _failed(result)
  written = result["data"]
  if not written["committed"]:
    note = "A benefit a payslip line already derives from is kept and switched off (is_active=false) instead of deleted."
    return _preview({"employee_id": employee_id, **to_employee_benefit_resource(written["preview"]), "note": note})
  deleted, deactivated = written["deleted"], written.get("deactivated") is True
  # A delete of a row that is not there matches nothing: the v1 route answers that with 404 too.
  if not deleted and not deactivated:
    return OperationOutcome(ok=False, code="NOT_FOUND", details={"resource": "employee_benefit"})
  return _data({"employee_id": employee_id, "employee_benefit_id": benefit_id, "deleted": deleted, "deactivated": deactivated})


# Recurring payslip lines (återkommande lönerader)

_LINE_FIELDS = ("item_type", "description", "amount", "account_number", "benefit_type", "valid_from", "valid_to", "is_active", "metadata")


def _recurring_line_fields(row: Fields) -> Fields:
  return {field: row[field] for field in _LINE_FIELDS}


def _recurring_line(row: Fields) -> Fields:
  return {
    "employee_recurring_line_id": row["id"],
    **_recurring_line_fields(row),
    "created_at": row["created_at"],
    "updated_at": row["updated_at"],
  }


async def _list_recurring_lines(ctx: OperationContext, input_: Fields, /, *, dry_run: bool) -> OperationOutcome:
  employee_id = input_["employee_id"]
  result = await list_employee_recurring_lines(ctx.session, company_id=ctx.company_id, employee_id=employee_id, is_active=input_.get("active"))
  if not result["ok"]:
    return _failed(result)
  return _data({"employee_id": employee_id, "recurring_lines": [_recurring_line(row) for row in result["data"]]})


async def _create_recurring_line(ctx: OperationContext, input_: Fields, /, *, dry_run: bool) -> OperationOutcome:
  body = dict(input_)
  employee_id = body.pop("employee_id")
  result = await create_employee_recurring_line(
    ctx.session, company_id=ctx.company_id, employee_id=employee_id, user_id=ctx.user_id, body=body, dry_run=dry_run
  )
  if not result["ok"]:
    return _failed(result)
  # A dry run answers the would-be row, which has no id yet.
  if result["data"]["id"] is None:
    return _preview({"employee_id": employee_id, **_recurring_line_fields(result["data"])})
  return _data({"employee_id": employee_id, **_recurring_line(result["data"])}, created=True)


async def _update_recurring_line(ctx: OperationContext, input_: Fields, /, *, dry_run: bool) -> OperationOutcome:
  patch = dict(input_)
  employee_id, line_id = patch.pop("employee_id"), patch.pop("employee_recurring_line_id")
  result = await update_employee_recurring_line(ctx.session, company_id=ctx.company_id, employee_id=employee_id, line_id=line_id, patch=patch, dry_run=dry_run)
  if not result["ok"]:
    return _failed(result)
  line = {"employee_id": employee_id, **_recurring_line(result["data"])}
  return _preview(line) if dry_run else _data(line)


async def _delete_recurring_line(ctx: OperationContext, input_: Fields, /, *, dry_run: bool) -> OperationOutcome:
  employee_id, line_id = input_["employee_id"], input_["employee_recurring_line_id"]
  result = await delete_employee_recurring_line(ctx.session, company_id=ctx.company_id, employee_id=employee_id, line_id=line_id, dry_run=dry_run)
  if not result["ok"]:
    return _failed(result)
  deleted, line = result["data"]["deleted"], {"employee_id": employee_id, "employee_recurring_line_id": line_id}
  if dry_run:
    return _preview({**line, "would_delete": deleted, "would_deactivate": not deleted})
  return _data({**line, "deleted": deleted, "deactivated": not deleted})


async def _delete_employee(ctx: OperationContext, input_: Fields, /, *, dry_run: bool) -> OperationOutcome:
  employee_id = input_["employee_id"]
  result = await soft_delete_employee(ctx.session, company_id=ctx.company_id, employee_id=employee_id, dry_run=dry_run)
  if not result["ok"]:
    code = result["code"]
    if code == "EMPLOYEE_NOT_FOUND":
      return OperationOutcome(ok=False, code=code)
    # An incomplete jämkning beslut on the row blocks the update (#2697): the sentence says what to complete or clear.
    if code == "VALIDATION_ERROR":
      return OperationOutcome(ok=False, code=code, details=result["details"], message_sv=result["details"]["message"])
    # A database failure travels as the raw error, so MCP classifies it (a timeout is retryable) as it does any other.
    return OperationOutcome(ok=False, code=code, error=result["cause"])
  employee = result["data"]["employee"]
  if not result["data"]["committed"]:
    return _preview(
      {
        "employee_id": employee_id,
        "first_name": employee["first_name"],
        "last_name": employee["last_name"],
        "currently_active": employee["is_active"],
        "would_deactivate": employee["is_active"],
        "note": "The employee is kept for the salary history and left out of new salary runs; nothing is deleted.",
      }
    )
  return _data({"employee_id": employee_id, "is_active": False, "changed": result["data"]["changed"]})


_EMPLOYEE_EXAMPLE_ID = "emp_a8f1…"
_META = {"request_id": "req_…", "api_version": "2026-05-12"}
_WORKED_DAY_EXAMPLE = {
  "carried_to_run_id": None,
  "created_at": "2026-03-05T08:00:00Z",
  "end_time": "06:00:00",
  "hours": 8,
  "notes": None,
  "salary_worked_day_id": "wd_91d2…",
  "start_time": "22:00:00",
  "updated_at": "2026-03-05T08:00:00Z",
  "work_date": "2026-03-02",
}
_BENEFIT_EXAMPLE = {
  "annual_market_value": None,
  "benefit_type": "car",
  "created_at": "2026-01-05T09:12:00Z",
  "description": "Bilförmån Volvo XC40",
  "employee_benefit_id": "ben_4f2a…",
  "is_active": True,
  "metadata": {},
  "monthly_value": 4275,
  "updated_at": "2026-01-05T09:12:00Z",
  "valid_from": "2026-01-01",
  "valid_to": None,
}
_RECURRING_LINE_EXAMPLE = {
  "account_number": None,
  "amount": -670.17,
  "benefit_type": None,
  "created_at": "2026-01-02T09:00:00Z",
  "description": "Förmånscykel bruttolöneavdrag",
  "employee_recurring_line_id": "erl_5b1c…",
  "is_active": True,
  "item_type": "gross_deduction_other",
  "metadata": {},
  "updated_at": "2026-01-02T09:00:00Z",
  "valid_from": "2026-01-01",
  "valid_to": None,
}
_LOCKED_BY_RUN_PITFALL = "Days a salary run that is calculated (review), approved, paid or booked has read are locked: SALARY_REGISTER_DATES_LOCKED_BY_RUN names the run (details.reason) and nothing is written, dry runs included. Draft runs never lock. A run in review or approved, neither paid nor declared: revert it to draft first (gnubok_unapprove_salary_run for an approved run, then gnubok_revert_salary_run)."
_LATE_DAY_PITFALL = "Hours on a date a paid, booked or declared run already read, not registered yet, are a late day (details.reason late_day_needs_later_run): pass carried_to_run_id = the next ordinary run that is neither paid nor declared (details.later_salary_run), a draft with the employee on it, paid the way their own period was. That run pays them on top of its own hours and names the dates on the payslip. Never correct the paid run for this: a correction run never takes late hours. A wrong carried_to_run_id answers SALARY_REGISTER_LATE_DAY_REFUSED with details.reason."
_DERIVED_PITFALL = "Lines are derived again on every calculation of a run whose payment_date is within valid_from..valid_to (valid_to null = open-ended): a hand edit to a derived payslip row is overwritten by the next gnubok_calculate_salary_run."
_SIGN_PITFALL = "The amount follows the item_type: a deduction is negative (e.g. -670.17 for a benefit bike bruttolöneavdrag); a text row (item_type text) has none: omit amount (0 is accepted) and put the words in description, e.g. how the salary is built up. The wrong sign, or an amount on a text row, is refused with VALIDATION_ERROR on amount."
_ADDITION_PITFALL = "Recurring additions (a personligt tillägg next to Grundlön, a cash allowance) are refused: proration, absence deductions, sjuklön, semestertillägg and the OB rate read only monthly_salary, so a standing tillägg row would be paid in full through sick leave. Put a standing raise on monthly_salary (gnubok_update_employee) and explain the split with a text row."
_BENEFIT_PAYMENT_PITFALL = "net_deduction_benefit_payment (the employee pays for a benefit) lowers that benefit's taxable value; benefit_type names it (car, meals, ...) and must be a benefit the employee has. With two or more benefit types an unnamed payment is refused (VALIDATION_ERROR on benefit_type)."
_ACCOUNT_PITFALL = "account_number overrides the default BAS account for the derived payslip row; null lets the engine map the item type. A text row has no account: account_number is ignored."

EMPLOYEES_WORKED_DAYS_LIST = Operation(
  id="employees.worked-days.list",
  kind="read",
  scope="payroll:read",
  risk="low",
  reversible=False,
  docs=OperationDocs(
    summary="List worked days (hours per date) for an employee in a date range.",
    description="Returns the per-day worked-hours rows (tidrapport) between from and to (inclusive, at most 92 days): hours, the optional shift window (start_time/end_time) and notes. The bounded range is the page: there is no cursor.",
    use_when="You need what is registered for an hourly employee before running payroll, to reconcile with an external time-tracking system, or to verify the hours the salary engine will pick up.",
    do_not_use_for="Absence (sick, vab, parental leave): gnubok_list_absence. The derived pay (hourly gross, OB lines): it is on the salary run after gnubok_calculate_salary_run (gnubok_get_salary_run).",
    pitfalls=(
      "A range over 92 days is refused with VALIDATION_ERROR: iterate quarters instead.",
      "gnubok_calculate_salary_run reads these rows by the run's deviation window (deviation_period_start..deviation_period_end), not the pay month: check the run's window before calculating.",
      "One row per date: two shifts on the same day are ONE row with the combined hours (and the shift window of the OB-relevant one).",
    ),
    example={
      "request": {"employee_id": _EMPLOYEE_EXAMPLE_ID, "from": "2026-03-01", "to": "2026-03-31"},
      "response": {
        "data": {"employee_id": _EMPLOYEE_EXAMPLE_ID, "from": "2026-03-01", "to": "2026-03-31", "worked_days": [_WORKED_DAY_EXAMPLE]},
        "meta": _META,
      },
    },
  ),
  input=WorkedDaysRangeListInput,
  output=WorkedDaysOutput,
  error_codes=(
    "EMPLOYEE_NOT_FOUND",
    "VALIDATION_ERROR",
  ),
  mcp=OperationMcpBinding(
    name="gnubok_list_worked_days",
    title="List Worked Days",
    description="Worked hours per date (tidrapport) registered for an hourly employee over at most 92 days, with shift start and end times for OB. These rows are what a salary run sums into hourly pay when it is calculated.",
    keywords=(
      "arbetade timmar",
      "tidrapport",
      "timmar",
      "timanställd",
      "timlön",
      "arbetstid",
      "ob",
      "skift",
    ),
  ),
  run=_list_days,
)

EMPLOYEES_WORKED_DAYS_UPSERT = Operation(
  id="employees.worked-days.upsert",
  kind="write",
  scope="payroll:write",
  risk="medium",
  reversible=True,
  docs=OperationDocs(
    summary="Register worked hours per day for an employee (bulk upsert).",
    description="Upserts 1..92 explicit per-day rows on the natural key (employee, work_date) in one atomic statement. A date already registered is overwritten with the new hours, shift window and notes (an omitted optional field is cleared, not carried forward). Replaying the same days converges on the same rows. Each work_date may appear once per call. The dry run (the staging preview) runs every check the write runs, the register lock included, and lists the days as they would be stored.",
    use_when="An external time-tracking or payroll system pushes an hourly employee's tidrapport for a period, including shift start and end times for OB (obekväm arbetstid) premiums, before the salary run is calculated.",
    do_not_use_for="Absence: gnubok_register_absence. Monthly-salaried staff without OB rules: their gross comes from the employee record, not from this register.",
    pitfalls=(
      "gnubok_calculate_salary_run reads these rows by the run's deviation window (deviation_period_start..deviation_period_end), not the pay month: register the hours on the dates they were actually worked.",
      "For an hourly employee the run's gross is hourly_rate x the sum of these hours, not a monthly salary.",
      "start_time/end_time feed the OB (shift premium) rules: a row without them is priced as an assumed 08:00-17:00 day, so a night or weekend shift earns no premium. Times are HH:MM or HH:MM:SS; end_time before start_time means the shift crosses midnight.",
      "Worked hours plus absence hours on one date may not exceed 24 (a database rule shared with absence): the whole call is refused with ABSENCE_HOURS_CONFLICT and nothing is written.",
      _LOCKED_BY_RUN_PITFALL,
      _LATE_DAY_PITFALL,
      "Registering hours does not recalculate a draft salary run: call gnubok_calculate_salary_run afterwards.",
    ),
    example={
      "request": {
        "days": [
          {"end_time": "06:00", "hours": 8, "start_time": "22:00", "work_date": "2026-03-02"},
          {"hours": 4, "notes": "Halvdag", "work_date": "2026-03-03"},
        ],
        "employee_id": _EMPLOYEE_EXAMPLE_ID,
      },
      "response": {"data": {"count": 2, "employee_id": _EMPLOYEE_EXAMPLE_ID, "worked_days": [_WORKED_DAY_EXAMPLE]}, "meta": _META},
    },
  ),
  input=WorkedDaysUpsertInput,
  output=WorkedDaysUpsertedOutput,
  error_codes=(
    "EMPLOYEE_NOT_FOUND",
    "VALIDATION_ERROR",
    "ABSENCE_HOURS_CONFLICT",
    "SALARY_REGISTER_DATES_LOCKED_BY_RUN",
    "SALARY_REGISTER_LATE_DAY_REFUSED",
  ),
  mcp=OperationMcpBinding(
    name="gnubok_set_worked_days",
    title="Set Worked Days",
    description="Stage registering worked hours per date for an hourly employee (1-92 days, optional shift window for OB). A date already registered is overwritten. Hours on a date a paid run already read go to the next draft run via carried_to_run_id. Recalculate the draft run afterwards.",
    keywords=(
      "registrera timmar",
      "arbetade timmar",
      "tidrapport",
      "timanställd",
      "timlön",
      "ob-tillägg",
      "skift",
      "arbetstid",
    ),
    stage=OperationStage(pending_type="set_worked_days", title=_worked_days_title),
  ),
  run=_upsert_days,
)

EMPLOYEES_WORKED_DAYS_DELETE = Operation(
  id="employees.worked-days.delete",
  kind="write",
  scope="payroll:write",
  risk="medium",
  reversible=False,
  docs=OperationDocs(
    summary="Delete worked days for an employee in a date range.",
    description="Deletes the per-day worked-hours rows between from and to (inclusive); one day is from = to. Answers deleted_count so the caller can verify how many rows went. The dry run (the staging preview) counts the rows that would be deleted and checks the register lock.",
    use_when="Hours were pushed for the wrong employee or the wrong dates, or a time-tracking re-sync needs a clean period before the days are registered again.",
    do_not_use_for="Correcting the hours of a day: register the day again with gnubok_set_worked_days, which overwrites it. Rows a calculated, approved, paid or booked run reads (through its window, or a late day carried to it): the delete is refused.",
    pitfalls=(
      "deleted_count 0 means nothing matched: not an error.",
      _LOCKED_BY_RUN_PITFALL,
      "Hours a draft run has already summed stay in the run until gnubok_calculate_salary_run is called again.",
    ),
    example={
      "request": {"employee_id": _EMPLOYEE_EXAMPLE_ID, "from": "2026-03-02", "to": "2026-03-03"},
      "response": {"data": {"deleted_count": 2, "employee_id": _EMPLOYEE_EXAMPLE_ID, "from": "2026-03-02", "to": "2026-03-03"}, "meta": _META},
    },
  ),
  input=WorkedDaysRangeInput,
  output=WorkedDaysDeletedOutput,
  error_codes=(
    "EMPLOYEE_NOT_FOUND",
    "SALARY_REGISTER_DATES_LOCKED_BY_RUN",
  ),
  mcp=OperationMcpBinding(
    name="gnubok_delete_worked_days",
    title="Delete Worked Days",
    description="Stage removing the worked hours registered for an employee in a date range (from = to for one day). Rows a calculated, approved, paid or booked salary run reads are refused; a late day carried to a draft run can go. The preview counts the rows that would go.",
    keywords=(
      "ta bort timmar",
      "radera tidrapport",
      "arbetade timmar",
      "tidrapport",
      "timanställd",
    ),
    stage=OperationStage(
      pending_type="delete_worked_days", title=lambda input_, _preview=None: f"Ta bort arbetade timmar {_date_span(input_['from'], input_['to'])}"
    ),
  ),
  run=_delete_days,
)

EMPLOYEES_BENEFITS_LIST = Operation(
  id="employees.benefits.list",
  kind="read",
  scope="payroll:read",
  risk="low",
  reversible=False,
  docs=OperationDocs(
    summary="List the benefits (förmåner) registered on an employee.",
    description="Returns every benefit row on the employee, active and inactive, newest validity window first (valid_from, then created_at, descending). Optional active filter. No cursor: an employee carries a handful of rows.",
    use_when="You need to see which förmåner the salary engine will derive for an employee (bilförmån, kostförmån, cykelförmån, bostad, friskvård, annat), reconcile against an HR system, or find the employee_benefit_id to update or remove.",
    do_not_use_for="The derived payslip line and its tax effect: it is on the salary run after gnubok_calculate_salary_run. Standing deductions (bruttolöneavdrag, fackavgift): gnubok_list_employee_recurring_lines.",
    pitfalls=(
      "The monthly förmånsvärde is added to the tax and arbetsgivaravgift basis when a run is calculated; it is never paid out.",
      "A run derives a row when is_active is true and valid_from <= payment_date <= valid_to (valid_to null = open-ended). Rows outside that window are listed here but derive nothing.",
      "annual_market_value is set for bike benefits only (read from the stored calculation inputs); other types carry null.",
    ),
    example={
      "request": {"employee_id": _EMPLOYEE_EXAMPLE_ID},
      "response": {"data": {"benefits": [_BENEFIT_EXAMPLE], "employee_id": _EMPLOYEE_EXAMPLE_ID}, "meta": _META},
    },
  ),
  input=ListBenefitsInput,
  output=BenefitsOutput,
  error_codes=("EMPLOYEE_NOT_FOUND",),
  mcp=OperationMcpBinding(
    name="gnubok_list_employee_benefits",
    title="List Employee Benefits",
    description="The förmåner (car, meals, housing, bike, wellness, other) registered on an employee, active and inactive, with the monthly förmånsvärde a salary run adds to the tax and avgift basis while the row is valid.",
    keywords=(
      "förmåner",
      "förmån",
      "bilförmån",
      "kostförmån",
      "cykelförmån",
      "bostadsförmån",
      "friskvård",
      "förmånsvärde",
    ),
  ),
  run=_list_benefits,
)

EMPLOYEES_BENEFITS_CREATE = Operation(
  id="employees.benefits.create",
  kind="write",
  scope="payroll:write",
  risk="medium",
  reversible=True,
  docs=OperationDocs(
    summary="Register a benefit (förmån) on an employee.",
    description="Creates a standing monthly förmånsvärde row. benefit_type is one of bike, car, meals, housing, wellness, other. Every type except bike takes monthly_value: the schablon value you already know. bike takes annual_market_value and the server derives monthly_value = max(0, annual_market_value - 3000) / 12 (Skatteverket schablon, 3 000 kr a year tax-free), storing the inputs in metadata. The dry run (the staging preview) is the row that would be inserted, derived values included.",
    use_when="\"Anna gets a company car from January\": register the schablon value once and every run inside the validity window derives the line. Also when moving an employee register over from another payroll system.",
    do_not_use_for="Computing a bilförmån from the car (nybilspris, miljöbil, fordonsskatt): do that with Skatteverket's calculator and send the result. Standing deductions such as a bruttolöneavdrag for the same car: gnubok_add_employee_recurring_line. A one-off taxable addition on one payslip: a line on that salary run.",
    pitfalls=(
      "The förmånsvärde is added to the tax and arbetsgivaravgift basis when a run is calculated: skatteavdrag and avgifter go up, nothing is paid out. Registering a benefit does not recalculate an open run; call gnubok_calculate_salary_run afterwards.",
      "car (bilförmån) is the monthly schablon value you computed (Skatteverket, including miljöbil and mileage reductions); nothing computes it from the car.",
      "bike takes annual_market_value, not monthly_value: the server derives the monthly value with the 3 000 kr a year tax-free allowance. A monthly_value sent next to annual_market_value on a bike row is ignored.",
      "valid_from and valid_to gate which runs pick the row up: a run derives the line when valid_from <= payment_date <= valid_to (valid_to omitted = open-ended). Both dates are inclusive; valid_to before valid_from is refused.",
    ),
    example={
      "request": {
        "annual_market_value": 15000,
        "benefit_type": "bike",
        "description": "Cykelförmån",
        "employee_id": _EMPLOYEE_EXAMPLE_ID,
        "valid_from": "2026-03-01",
      },
      "response": {
        "data": {
          "annual_market_value": 15000,
          "benefit_type": "bike",
          "created_at": "2026-02-20T10:00:00Z",
          "description": "Cykelförmån",
          "employee_benefit_id": "ben_91d2…",
          "employee_id": _EMPLOYEE_EXAMPLE_ID,
          "is_active": True,
          "metadata": {"annual_market_value": 15000, "annual_taxable": 12000, "tax_free_portion": 3000},
          "monthly_value": 1000,
          "updated_at": "2026-02-20T10:00:00Z",
          "valid_from": "2026-03-01",
          "valid_to": None,
        },
        "meta": _META,
      },
    },
  ),
  input=AddBenefitInput,
  output=EmployeeBenefitOutput,
  error_codes=(
    "EMPLOYEE_NOT_FOUND",
    "VALIDATION_ERROR",
  ),
  mcp=OperationMcpBinding(
    name="gnubok_add_employee_benefit",
    title="Add Employee Benefit",
    description="Stage a standing förmån on an employee: the monthly förmånsvärde you supply (e.g. bilförmån from Skatteverket's calculator; bike takes annual_market_value). Each run paid within valid_from..valid_to adds it to the tax basis. One month only (kostförmån): gnubok_add_payslip_line.",
    keywords=(
      "lägg till förmån",
      "ny förmån",
      "bilförmån",
      "förmånsbil",
      "kostförmån",
      "cykelförmån",
      "bostadsförmån",
      "friskvård",
      "förmånsvärde",
    ),
    stage=OperationStage(pending_type="add_employee_benefit", title=lambda input_, _preview=None: f"Lägg till förmån: {input_['description']}"),
  ),
  run=_create_benefit,
)

EMPLOYEES_BENEFITS_UPDATE = Operation(
  id="employees.benefits.update",
  kind="write",
  scope="payroll:write",
  risk="medium",
  reversible=True,
  docs=OperationDocs(
    summary="Partially update a benefit (förmån) on an employee.",
    description="Changes the supplied fields: description, monthly_value, valid_from, valid_to (null clears it), is_active, metadata, and for bike rows annual_market_value (the server derives monthly_value again). benefit_type cannot change: remove the benefit and register a new one. The dry run (the staging preview) is the merged row.",
    use_when="The förmånsvärde changes (a new schablon for the year, a new bike price), the benefit ends (set valid_to), or it should pause without losing the row (is_active=false).",
    do_not_use_for="Changing the benefit kind: remove it and register a new one. Changing the derived line on one salary run only: that line belongs to the run, the register stays as it is.",
    pitfalls=(
      "valid_from and valid_to are checked against the stored row merged with the change: a valid_to before the stored valid_from is refused (VALIDATION_ERROR on valid_to).",
      "annual_market_value is accepted on bike rows only and overrides any monthly_value in the same call.",
      "A change does not recalculate an open run: call gnubok_calculate_salary_run afterwards.",
      "To stop a benefit a calculated run already used, set is_active=false or valid_to; the derived line stays on a draft run until it is recalculated.",
    ),
    example={
      "request": {"employee_benefit_id": "ben_4f2a…", "employee_id": _EMPLOYEE_EXAMPLE_ID, "valid_to": "2026-06-30"},
      "response": {
        "data": {
          "annual_market_value": None,
          "benefit_type": "car",
          "created_at": "2026-01-05T09:12:00Z",
          "description": "Bilförmån Volvo XC40",
          "employee_benefit_id": "ben_4f2a…",
          "employee_id": _EMPLOYEE_EXAMPLE_ID,
          "is_active": True,
          "metadata": {},
          "monthly_value": 4275,
          "updated_at": "2026-06-02T14:40:00Z",
          "valid_from": "2026-01-01",
          "valid_to": "2026-06-30",
        },
        "meta": _META,
      },
    },
  ),
  input=UpdateBenefitInput,
  output=EmployeeBenefitOutput,
  error_codes=(
    "NOT_FOUND",
    "VALIDATION_ERROR",
  ),
  mcp=OperationMcpBinding(
    name="gnubok_update_employee_benefit",
    title="Update Employee Benefit",
    description="Stage a change to an employee's förmån: monthly value, validity (valid_to ends it), is_active or description. The benefit type cannot change. A draft salary run keeps the old line until it is recalculated.",
    keywords=(
      "ändra förmån",
      "förmånsvärde",
      "avsluta förmån",
      "pausa förmån",
      "bilförmån",
      "cykelförmån",
    ),
    stage=OperationStage(pending_type="update_employee_benefit", title=fixed_title("Ändra förmån")),
  ),
  run=_update_benefit,
)

EMPLOYEES_BENEFITS_DELETE = Operation(
  id="employees.benefits.delete",
  kind="write",
  scope="payroll:write",
  risk="medium",
  reversible=False,
  docs=OperationDocs(
    summary="Remove a benefit (förmån) from an employee.",
    description="Removes the benefit, the same operation the dashboard performs. A row no payslip line derives from is deleted; a row a calculated run already derived a line from is kept and switched off (is_active=false), so the chain from a possibly booked verifikat back to its förmån stays intact (BFL 5 kap 6-7 §). Answers deleted and deactivated. The dry run (the staging preview) is the row that would be removed.",
    use_when="A benefit was registered by mistake, or it has ended and no longer needs to be listed as active.",
    do_not_use_for="Ending a benefit on a date while it stays active until then: gnubok_update_employee_benefit with valid_to. Removing the derived line from one salary run: edit that run.",
    pitfalls=(
      "deleted=false with deactivated=true is a success: a payslip line already derives from the benefit, so it is kept, switched off, and never derived again.",
      "Removing or deactivating a benefit does not recalculate an open run: the derived line stays on a draft run until gnubok_calculate_salary_run drops it. A booked run is never changed.",
      "A benefit id that is not on this employee answers NOT_FOUND.",
    ),
    example={
      "request": {"employee_benefit_id": "ben_9c2e…", "employee_id": _EMPLOYEE_EXAMPLE_ID},
      "response": {"data": {"deactivated": False, "deleted": True, "employee_benefit_id": "ben_9c2e…", "employee_id": _EMPLOYEE_EXAMPLE_ID}, "meta": _META},
    },
  ),
  input=BenefitInput,
  output=BenefitRemovedOutput,
  error_codes=("NOT_FOUND",),
  mcp=OperationMcpBinding(
    name="gnubok_delete_employee_benefit",
    title="Delete Employee Benefit",
    description="Stage removing a förmån from an employee. A benefit a calculated salary run already derived a payslip line from is kept and deactivated instead, so the line keeps its source. To end it on a date, update valid_to instead.",
    keywords=(
      "ta bort förmån",
      "radera förmån",
      "avsluta förmån",
      "bilförmån",
      "förmån",
    ),
    stage=OperationStage(pending_type="delete_employee_benefit", title=fixed_title("Ta bort förmån")),
  ),
  run=_delete_benefit,
)

EMPLOYEES_RECURRING_LINES_LIST = Operation(
  id="employees.recurring-lines.list",
  kind="read",
  scope="payroll:read",
  risk="low",
  reversible=False,
  docs=OperationDocs(
    summary="List recurring payslip lines for an employee.",
    description="Returns the employee's standing monthly payslip rows (gross and net deductions such as a benefit bike bruttolöneavdrag, a union fee, or a net deduction for a benefit the employee pays for, and text rows explaining the payslip), newest valid_from first. Active and deactivated lines unless active filters them.",
    use_when="You need to see what the salary engine derives for an employee every month, to reconcile with an HR system, or to find the employee_recurring_line_id to update or delete.",
    do_not_use_for="The derived payslip rows of one run: they are on the salary run after gnubok_calculate_salary_run. Taxable benefits in kind (bilförmån, kostförmån): gnubok_list_employee_benefits.",
    pitfalls=(
      _DERIVED_PITFALL,
      _SIGN_PITFALL,
      _ACCOUNT_PITFALL,
      "Deactivated lines (is_active=false) are listed too: a line a run has derived from cannot be deleted, only deactivated, so history keeps it.",
    ),
    example={
      "request": {"employee_id": _EMPLOYEE_EXAMPLE_ID},
      "response": {"data": {"employee_id": _EMPLOYEE_EXAMPLE_ID, "recurring_lines": [_RECURRING_LINE_EXAMPLE]}, "meta": _META},
    },
  ),
  input=ListRecurringLinesInput,
  output=RecurringLinesOutput,
  error_codes=("EMPLOYEE_NOT_FOUND",),
  mcp=OperationMcpBinding(
    name="gnubok_list_employee_recurring_lines",
    title="List Recurring Payslip Lines",
    description="An employee's recurring payslip lines (bruttolöneavdrag, fackavgift, nettolöneavdrag, textrad): standing monthly deductions and payslip text every salary run derives while the line is valid. Active and deactivated lines.",
    keywords=(
      "återkommande lönerad",
      "löneavdrag",
      "bruttolöneavdrag",
      "nettolöneavdrag",
      "fackavgift",
      "förmånscykel",
      "löneväxling",
      "textrad",
    ),
  ),
  run=_list_recurring_lines,
)

EMPLOYEES_RECURRING_LINES_CREATE = Operation(
  id="employees.recurring-lines.create",
  kind="write",
  scope="payroll:write",
  risk="medium",
  reversible=True,
  docs=OperationDocs(
    summary="Create a recurring payslip line for an employee.",
    description="Adds a standing monthly payslip row. From the next calculation on, every salary run whose payment_date is within valid_from..valid_to derives a payslip line from it, with its flags (taxable, avgift basis, gross or net deduction) fixed by item_type. Amounts are kept to whole öre. A text row (item_type text) carries words only (no amount, account or flags) and is printed under the base salary on every payslip, without reaching tax, AGI or the booking. The dry run (the staging preview) is the row that would be inserted.",
    use_when="An employee starts a benefit bike bruttolöneavdrag, a union fee, a monthly net deduction for a benefit they pay for, or any other deduction that repeats every month until further notice; or every payslip should explain how the salary is built up (item_type text).",
    do_not_use_for="A one-off deduction on a single payslip: a line on that salary run. Additions (a personligt tillägg, a monthly allowance paid in cash): refused, a standing raise goes on monthly_salary (gnubok_update_employee) and a one-off addition on that salary run. Taxable benefits in kind: gnubok_add_employee_benefit.",
    pitfalls=(
      _SIGN_PITFALL,
      _ADDITION_PITFALL,
      "valid_to must be on or after valid_from (inclusive); omit it for an open-ended line.",
      _BENEFIT_PAYMENT_PITFALL,
      _ACCOUNT_PITFALL,
      "Creating a line does not recalculate an open salary run: call gnubok_calculate_salary_run afterwards.",
    ),
    example={
      "request": {
        "amount": -670.17,
        "description": "Förmånscykel bruttolöneavdrag",
        "employee_id": _EMPLOYEE_EXAMPLE_ID,
        "item_type": "gross_deduction_other",
        "valid_from": "2026-01-01",
      },
      "response": {
        "data": {
          "account_number": None,
          "amount": -670.17,
          "benefit_type": None,
          "created_at": "2026-01-02T09:00:00Z",
          "description": "Förmånscykel bruttolöneavdrag",
          "employee_id": _EMPLOYEE_EXAMPLE_ID,
          "employee_recurring_line_id": "erl_5b1c…",
          "is_active": True,
          "item_type": "gross_deduction_other",
          "metadata": {},
          "updated_at": "2026-01-02T09:00:00Z",
          "valid_from": "2026-01-01",
          "valid_to": None,
        },
        "meta": _META,
      },
    },
  ),
  input=AddRecurringLineInput,
  output=EmployeeRecurringLineOutput,
  error_codes=(
    "EMPLOYEE_NOT_FOUND",
    "VALIDATION_ERROR",
  ),
  mcp=OperationMcpBinding(
    name="gnubok_add_employee_recurring_line",
    title="Add Recurring Payslip Line",
    description="Stage a recurring payslip line, derived into every salary run paid within valid_from..valid_to: a deduction (negative amount) or a text row (item_type text, no amount). Additions are refused.",
    keywords=(
      "återkommande avdrag",
      "återkommande lönerad",
      "bruttolöneavdrag",
      "nettolöneavdrag",
      "fackavgift",
      "löneväxling",
      "förmånscykel",
      "textrad",
    ),
    stage=OperationStage(
      pending_type="add_employee_recurring_line", title=lambda input_, _preview=None: f"Lägg till återkommande lönerad: {input_['description']}"
    ),
  ),
  run=_create_recurring_line,
)

EMPLOYEES_RECURRING_LINES_UPDATE = Operation(
  id="employees.recurring-lines.update",
  kind="write",
  scope="payroll:write",
  risk="medium",
  reversible=True,
  docs=OperationDocs(
    summary="Update a recurring payslip line.",
    description="Changes description, amount, account_number, valid_from, valid_to, is_active or metadata on a recurring line. The amount sign is checked against the stored item_type and the validity period against the stored dates merged with the change. A text row keeps no amount (anything but 0 is refused) and no account (account_number is ignored). item_type cannot change: delete the line and create a new one. The dry run (the staging preview) is the merged row.",
    use_when="The monthly deduction changed (a new bike lease amount), the line ends on a known date (set valid_to), or it should pause without losing history (is_active=false).",
    do_not_use_for="Changing the kind of line (gross to net deduction): delete it and create a new one. Fixing one payslip only: edit the line on that salary run.",
    pitfalls=(
      _DERIVED_PITFALL,
      _SIGN_PITFALL,
      "A change that leaves valid_to before valid_from on the merged row is refused (VALIDATION_ERROR on valid_to); valid_to: null makes the line open-ended again.",
      "Runs already calculated keep their derived rows until they are recalculated; booked runs are never touched.",
    ),
    example={
      "request": {"amount": -700, "employee_id": _EMPLOYEE_EXAMPLE_ID, "employee_recurring_line_id": "erl_5b1c…", "valid_to": "2026-12-31"},
      "response": {
        "data": {
          "account_number": None,
          "amount": -700,
          "benefit_type": None,
          "created_at": "2026-01-02T09:00:00Z",
          "description": "Förmånscykel bruttolöneavdrag",
          "employee_id": _EMPLOYEE_EXAMPLE_ID,
          "employee_recurring_line_id": "erl_5b1c…",
          "is_active": True,
          "item_type": "gross_deduction_other",
          "metadata": {},
          "updated_at": "2026-01-02T09:00:00Z",
          "valid_from": "2026-01-01",
          "valid_to": "2026-12-31",
        },
        "meta": _META,
      },
    },
  ),
  input=UpdateRecurringLineInput,
  output=EmployeeRecurringLineOutput,
  error_codes=(
    "NOT_FOUND",
    "VALIDATION_ERROR",
  ),
  mcp=OperationMcpBinding(
    name="gnubok_update_employee_recurring_line",
    title="Update Recurring Payslip Line",
    description="Stage a change to a recurring payslip line: amount (negative on a deduction, none on a text row), description, account, validity (valid_to ends it) or is_active. item_type cannot change. Recalculate a draft salary run afterwards.",
    keywords=(
      "ändra löneavdrag",
      "ändra återkommande lönerad",
      "bruttolöneavdrag",
      "fackavgift",
      "avsluta avdrag",
    ),
    stage=OperationStage(pending_type="update_employee_recurring_line", title=fixed_title("Ändra återkommande lönerad")),
  ),
  run=_update_recurring_line,
)

EMPLOYEES_RECURRING_LINES_DELETE = Operation(
  id="employees.recurring-lines.delete",
  kind="write",
  scope="payroll:write",
  risk="medium",
  reversible=False,
  docs=OperationDocs(
    summary="Delete a recurring payslip line, or deactivate it if a run already used it.",
    description="Removes the line when no salary run has derived a payslip row from it. Once a run has, the database refuses the delete and the line is deactivated instead (is_active=false): the payslip row keeps its provenance, the next calculation of a draft run drops the derived row, and nothing is derived again. Answers deleted, or deleted=false with deactivated=true. The dry run (the staging preview) says which of the two will happen.",
    use_when="The deduction ends and there is no end date to keep (a union fee stops, the bike lease is returned), or the line was created by mistake.",
    do_not_use_for="Ending a line on a future date: gnubok_update_employee_recurring_line with valid_to, so the remaining months still derive. Removing a derived row from one draft payslip: edit that run.",
    pitfalls=(
      "deleted=false with deactivated=true is a success, not an error: a run already derived from the line, so it is kept for history and switched off.",
      "A line id that is not on this employee answers NOT_FOUND.",
    ),
    example={
      "request": {"employee_id": _EMPLOYEE_EXAMPLE_ID, "employee_recurring_line_id": "erl_5b1c…"},
      "response": {
        "data": {"deactivated": False, "deleted": True, "employee_id": _EMPLOYEE_EXAMPLE_ID, "employee_recurring_line_id": "erl_5b1c…"},
        "meta": _META,
      },
    },
  ),
  input=RecurringLineInput,
  output=RecurringLineRemovedOutput,
  error_codes=("NOT_FOUND",),
  mcp=OperationMcpBinding(
    name="gnubok_delete_employee_recurring_line",
    title="Delete Recurring Payslip Line",
    description="Stage removing a recurring payslip line. A line a salary run already derived from is kept and deactivated instead, so its payslip rows keep their source; the preview says which will happen. To end it on a date, update valid_to instead.",
    keywords=(
      "ta bort löneavdrag",
      "ta bort återkommande lönerad",
      "avsluta avdrag",
      "fackavgift",
      "bruttolöneavdrag",
    ),
    stage=OperationStage(pending_type="delete_employee_recurring_line", title=fixed_title("Ta bort återkommande lönerad")),
  ),
  run=_delete_recurring_line,
)

EMPLOYEES_DELETE = Operation(
  id="employees.delete",
  kind="write",
  scope="payroll:write",
  risk="medium",
  reversible=True,
  docs=OperationDocs(
    summary="Remove an employee who has left: the employee is deactivated, never deleted.",
    description="Sets is_active=false. The row is kept, because past salary runs reference it and their verifikationer are räkenskapsinformation under BFL 7 kap: every employee is handled this way, with or without salary history. New salary runs leave an inactive employee out and one cannot be added to a run; runs that already include the employee are not changed. Deactivating an inactive employee changes nothing. The dry run (the staging preview) names the employee and says whether anything would change.",
    use_when="An employee has left the company and should no longer appear in active rosters or be included in new salary runs.",
    do_not_use_for="Recording the last day of employment: set employment_end with gnubok_update_employee. Erasing personal data: the row, its personnummer and the salary history are all kept.",
    pitfalls=(
      "Undo with gnubok_update_employee and is_active true (v1: PATCH is_active=true). An inactive employee is only listed by gnubok_list_employees with active_only false.",
      "The row is not removed: registering the same person again with gnubok_create_employee is refused with EMPLOYEE_DUPLICATE_PERSONNUMMER.",
      "Past salary runs, payslips and AGI keep showing the employee.",
    ),
    example={
      "request": {"employee_id": _EMPLOYEE_EXAMPLE_ID},
      "response": {"data": {"changed": True, "employee_id": _EMPLOYEE_EXAMPLE_ID, "is_active": False}, "meta": _META},
    },
  ),
  input=EmployeeInput,
  output=EmployeeRemovedOutput,
  error_codes=("EMPLOYEE_NOT_FOUND",),
  mcp=OperationMcpBinding(
    name="gnubok_delete_employee",
    title="Delete Employee",
    description="Stage removing an employee who has left: the employee is deactivated (is_active=false) and new salary runs leave them out. Nothing is deleted: the row, personnummer and salary history are kept (BFL 7 kap). Undo: gnubok_update_employee, is_active true.",
    keywords=(
      "ta bort anställd",
      "inaktivera anställd",
      "anställd har slutat",
      "slutat",
      "avregistrera anställd",
    ),
    stage=OperationStage(pending_type="delete_employee", title=fixed_title("Inaktivera anställd")),
  ),
  run=_delete_employee,
)

EMPLOYEE_SETUP_OPERATIONS: tuple[Operation, ...] = (
  EMPLOYEES_WORKED_DAYS_LIST,
  EMPLOYEES_WORKED_DAYS_UPSERT,
  EMPLOYEES_WORKED_DAYS_DELETE,
  EMPLOYEES_BENEFITS_LIST,
  EMPLOYEES_BENEFITS_CREATE,
  EMPLOYEES_BENEFITS_UPDATE,
  EMPLOYEES_BENEFITS_DELETE,
  EMPLOYEES_RECURRING_LINES_LIST,
  EMPLOYEES_RECURRING_LINES_CREATE,
  EMPLOYEES_RECURRING_LINES_UPDATE,
  EMPLOYEES_RECURRING_LINES_DELETE,
  EMPLOYEES_DELETE,
)
