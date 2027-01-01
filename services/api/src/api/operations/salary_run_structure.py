# ruff: noqa: E501 (the operations' prose, verbatim)
"""What goes into a salary run, for agents over MCP (port of src/lib/operations/salary-run-structure.ts): which runs exist, who is on a
draft run, the lines on each payslip, marking a run paid and correcting a booked run.

MCP only: the v1 doors are the hand-written /salary-runs routes, registered under these same operation ids, and binding the operations to
those paths would change their public contracts (bare `id` fields, 204 answers, their dry-run previews). Both doors run the same services in
api.salary, dry runs included: list_runs, run_employees, payslip_lines, correct_run and mark_paid. No rule lives here; each run translates
the service's answer into qualified ids.

Editing a line stays the hand-written gnubok_update_payslip_line, and booking the hand-written gnubok_book_salary_run, which also walks an
approved run through paid.
"""

from collections.abc import Mapping
from math import isfinite
from typing import Annotated, Any, Literal

from pydantic import Field, create_model

from api.agent.pending.errors import PartialCommitError
from api.common.api_schemas.salary import AddEmployeeToRunSchema, CreateSalaryLineItemSchema
from api.common.js_json import js_number
from api.common.shared_types import SalaryRunStatus
from api.common.zod import OMIT, ZBool, ZCoerceInt, ZInt, ZMoney, ZNumber, ZodModel, ZString, ZTrue, gte, lte, uuid
from api.money import round_ore_double, to_double
from api.operations.types import Fields, Operation, OperationContext, OperationDocs, OperationMcpBinding, OperationOutcome, OperationStage, fixed_title
from api.salary.correct_run import CorrectSalaryRunResult, correct_salary_run
from api.salary.list_runs import SalaryRunListFiltersSchema, list_salary_runs
from api.salary.mark_paid import mark_salary_run_paid
from api.salary.payslip_lines import create_payslip_line, delete_payslip_line
from api.salary.rows import db_message
from api.salary.run_employees import add_employee_to_run, remove_employee_from_run
from api.salary.text_rows import TEXT_ROW_MAX_LENGTH, is_text_row, normalize_text_row

type _Uuid = Annotated[ZString, uuid()]

_META: Fields = {"request_id": "req_…", "api_version": "2026-05-12"}
_RUN = "run_a8f1…"
# src/lib/api/v1/pagination.ts MAX_LIMIT.
_MAX_LIMIT = 100


class SalaryRunsInput(SalaryRunListFiltersSchema):
  period_month: Annotated[ZCoerceInt, gte(1), lte(12)] = Field(default=OMIT, description="Only runs for this month (1-12); combine with period_year.")
  cursor: ZString = Field(default=OMIT, description="next_cursor from the previous page. Omit for the first page.")
  limit: Annotated[ZCoerceInt, gte(1), lte(_MAX_LIMIT)] = Field(default=OMIT, description=f"Page size, 1-{_MAX_LIMIT} (default 50).")


class SalaryRunOutput(ZodModel):
  salary_run_id: _Uuid
  period_year: ZInt
  period_month: ZInt
  payment_date: ZString = Field(description="The payout date (YYYY-MM-DD); the run books on this date.")
  deviation_period_start: ZString | None = Field(description="First day of the avvikelseperiod absence and worked days are read from.")
  deviation_period_end: ZString | None
  status: SalaryRunStatus = Field(description="draft -> review (calculated) -> approved -> paid -> booked; corrected = replaced by a correction run.")
  voucher_series: ZString
  total_gross: ZMoney
  total_tax: ZMoney
  total_net: ZMoney
  total_avgifter: ZMoney
  total_employer_cost: ZMoney
  agi_generated_at: ZString | None
  agi_submitted_at: ZString | None
  approved_at: ZString | None
  paid_at: ZString | None
  booked_at: ZString | None
  created_at: ZString


class SalaryRunsOutput(ZodModel):
  salary_runs: list[SalaryRunOutput]
  next_cursor: ZString | None


class RunInput(ZodModel):
  salary_run_id: _Uuid = Field(description="The salary run (salary_run_id from gnubok_list_salary_runs).")


class RunEmployeeInput(RunInput):
  employee_id: _Uuid = Field(description="The employee: its id in gnubok_list_employees, employee_id on gnubok_get_salary_run. Not the salary_run_employee_id.")


def _described(schema: type[ZodModel], name: str, description: str | None) -> tuple[Any, Any]:
  """A field of a shared v1 body for create_model, described for agents; the body it comes from stays as it was."""
  info = schema.model_fields[name]
  return Annotated[info.annotation, *info.metadata, Field(description=description)], info.default


AddRunEmployeeInput: type[ZodModel] = create_model(
  "AddRunEmployeeInput",
  __base__=RunInput,
  **{  # type: ignore[call-overload]
    name: _described(AddEmployeeToRunSchema, name, description)
    for name, description in {
      "employee_id": "The employee to add: its id in gnubok_list_employees. Must be active.",
      "hours_worked": "Hours worked this period, for an hourly employee: seeds the Timlön line as hours x hourly rate. Omit for a monthly employee.",
    }.items()
  },
)


class RunEmployeeAddedOutput(ZodModel):
  salary_run_employee_id: _Uuid = Field(description="The employee's row on this run, not the employee id.")
  salary_run_id: _Uuid
  employee_id: _Uuid
  salary_type: ZString = Field(description="monthly or hourly.")
  employment_degree: ZNumber = Field(description="Sysselsättningsgrad in percent.")
  monthly_salary: ZMoney = Field(description="Full-time monthly salary taken onto the run; the Grundlön line applies employment_degree.")
  hours_worked: ZNumber | None
  tax_table_number: ZNumber | None
  tax_column: ZNumber | None


class RunEmployeeRemovedOutput(ZodModel):
  salary_run_id: _Uuid
  employee_id: _Uuid
  removed: Literal[True]


_LINE_DESCRIPTIONS: dict[str, str | None] = {
  "item_type": (
    "Pay: bonus, commission (provision), overtime (övertid, quantity = hours), other, correction; hourly_salary for extra hours at timlön on a monthly-paid payslip (quantity = hours, amount = hours × timlön). "
    + "text: a Textrad, words only, no amount. "
    + "Travel: traktamente_taxfree or traktamente_taxable (quantity = days), mileage_taxfree or mileage_taxable (milersättning, quantity = mil). "
    + "Deductions: gross_deduction_pension or gross_deduction_other (bruttolöneavdrag); net_deduction_advance (förskott), net_deduction_union, net_deduction_benefit_payment or net_deduction_other (nettolöneavdrag). "
    + "vacation: semesterdagar taken (quantity = days). benefit_meals (kostförmån at the year's schablon per måltid or dag) or benefit_other: a förmån this month only (standing: gnubok_add_employee_benefit). "
    + "sick_*, vab, parental_leave, overtime_50, overtime_100 and ob_* are derived from absence and worked hours: "
    + "a one-off OB amount goes on other. Not for the base salary (gnubok_set_run_salary; the payslip's own Grundlön or Timlön type is refused), absence (gnubok_register_absence) "
    + "or utlägg (gnubok_attach_salary_expense_claims)."
  ),
  "description": f'Text on the payslip, e.g. "Kvartalsbonus Q2". On a text row it is the whole row, at most {TEXT_ROW_MAX_LENGTH} characters.',
  "quantity": "Hours (övertid), days (traktamente, vacation days taken), mil (milersättning) or måltider (kostförmån). Not on a text row.",
  "unit_price": "SEK per unit, shown on the payslip; amount is not derived from it. Not on a text row.",
  "amount": "SEK, rounded to whole öre. Positive for pay, reimbursements and förmån, negative for a deduction. Required and non-zero on every line but a text row (omit it) and a vacation line carrying days; 0 kr is refused.",
  "account_number": "Override BAS account as a string. Omit for the default resolved at booking from item type and employee (owner 72xx, arbetare 70xx).",
  "sort_order": "Position on the payslip. Default 0.",
  "one_off_tax_percent": "Engångsskatt: the percentage you verified in Skatteverket's engångsbelopp table for this employee. Only on a positive taxable bonus, commission, other, correction or semesterersattning line. Omitted or null = the monthly tax table.",
  "vacation_category": "Only on item_type vacation: which days are taken. paid (Betalda, the default), extra_paid (Extra betalda), saved (Sparade), unpaid (Obetalda) or advance (Förskott).",
  "vacation_saved_year": "Only with vacation_category saved: the year (YYYY) the saved days come from. Omitted = oldest first.",
  # Explained by a pitfall.
  "settles_variable_vacation_pay": None,
}

# The v1 line body: the input names the employee, never the roster row (salary_run_employee_id).
AddPayslipLineInput: type[ZodModel] = create_model(
  "AddPayslipLineInput",
  __base__=RunEmployeeInput,
  **{  # type: ignore[call-overload]
    name: _described(CreateSalaryLineItemSchema, name, _LINE_DESCRIPTIONS[name])
    for name in CreateSalaryLineItemSchema.model_fields
    if name != "salary_run_employee_id"
  },
)


class PayslipLineOutput(ZodModel):
  salary_line_item_id: _Uuid
  salary_run_id: _Uuid
  salary_run_employee_id: _Uuid
  employee_id: _Uuid
  item_type: ZString
  description: ZString
  quantity: ZNumber | None
  unit_price: ZMoney | None
  amount: ZMoney
  is_taxable: ZBool
  is_avgift_basis: ZBool
  is_vacation_basis: ZBool
  is_gross_deduction: ZBool
  is_net_deduction: ZBool
  account_number: ZString | None = Field(description='BAS account, as a string (e.g. "7210").')
  sort_order: ZNumber
  one_off_tax_percent: ZNumber | None
  vacation_category: ZString | None
  vacation_saved_year: ZString | None
  settles_variable_vacation_pay: ZTrue = Field(
    default=OMIT, description="Present on a line added as semesterlön for rörliga lönedelar paid with the salary under a kollektivavtal."
  )


class DeletePayslipLineInput(RunInput):
  salary_line_item_id: _Uuid = Field(description="The line to delete (line_items[].salary_line_item_id from gnubok_get_payslip).")


class PayslipLineDeletedOutput(ZodModel):
  salary_run_id: _Uuid
  salary_line_item_id: _Uuid
  deleted: Literal[True]


class CorrectRunInput(ZodModel):
  salary_run_id: _Uuid = Field(description="The booked salary run to correct.")


class CorrectionRunOutput(ZodModel):
  salary_run_id: _Uuid = Field(description="The new draft: edit, calculate and book this run.")
  period_year: ZInt
  period_month: ZInt
  payment_date: ZString
  status: Literal["draft"]
  is_correction: Literal[True]
  corrects_run_id: _Uuid
  deviation_period_start: ZString | None
  deviation_period_end: ZString | None


class SalaryRunCorrectedOutput(ZodModel):
  original_run_id: _Uuid
  original_status: Literal["corrected"]
  correction_run: CorrectionRunOutput
  reversed_entry_ids: list[_Uuid] = Field(description="The original run's verifikat, now reversed with storno.")
  warnings: list[ZString] = Field(
    description="Problems after the correction run was created, e.g. an employee not copied: add them with gnubok_add_salary_run_employee."
  )


class MarkPaidInput(ZodModel):
  salary_run_id: _Uuid = Field(description="The approved salary run that was paid.")
  # Explained by the refusal it answers and a pitfall.
  confirm_payment_date_ahead: ZBool = OMIT


class RunPaidOutput(ZodModel):
  salary_run_id: _Uuid
  status: Literal["paid"]
  paid_at: ZString


def _data(data: Fields, *, created: bool = False) -> OperationOutcome:
  return OperationOutcome(ok=True, data=data, created=created)


def _preview(preview: Fields) -> OperationOutcome:
  return OperationOutcome(ok=True, dry_run=True, preview=preview)


def _failed(result: Mapping[str, Any]) -> OperationOutcome:
  return OperationOutcome(ok=False, code=result["code"], details=result.get("details"), error=result.get("error"))


async def _list(ctx: OperationContext, input_: Fields, /, *, dry_run: bool) -> OperationOutcome:
  result = await list_salary_runs(ctx.session, ctx.company_id, **{key: input_.get(key) for key in ("period_year", "period_month", "status", "cursor", "limit")})
  if not result["ok"]:
    return _failed(result)
  page = result["data"]
  runs = [{"salary_run_id": run["id"], **{key: value for key, value in run.items() if key != "id"}} for run in page["runs"]]
  return _data({"salary_runs": runs, "next_cursor": page["next_cursor"]})


async def _add_employee(ctx: OperationContext, input_: Fields, /, *, dry_run: bool) -> OperationOutcome:
  run_id = input_["salary_run_id"]
  result = await add_employee_to_run(
    ctx.session,
    company_id=ctx.company_id,
    salary_run_id=run_id,
    employee_id=input_["employee_id"],
    hours_worked=input_.get("hours_worked"),
    dry_run=dry_run,
  )
  if not result["ok"]:
    return _failed(result)
  row = result["data"]
  columns = ("employee_id", "salary_type", "employment_degree", "monthly_salary", "hours_worked", "tax_table_number", "tax_column")
  snapshot = {"salary_run_id": run_id, **{key: row[key] for key in columns}}
  if dry_run:
    return _preview({**snapshot, "note": "Seeds the Grundlön (or Timlön) line. Recalculate the run afterwards."})
  return _data({"salary_run_employee_id": row["id"], **snapshot}, created=True)


async def _remove_employee(ctx: OperationContext, input_: Fields, /, *, dry_run: bool) -> OperationOutcome:
  ids = {"salary_run_id": input_["salary_run_id"], "employee_id": input_["employee_id"]}
  result = await remove_employee_from_run(ctx.session, company_id=ctx.company_id, **ids, dry_run=dry_run)
  if not result["ok"]:
    return _failed(result)
  if dry_run:
    note = "Removes the employee and every payslip line of theirs on this run, manual ones included. The employee record is untouched."
    return _preview({**ids, "would_remove": True, "note": note})
  return _data({**ids, "removed": True})


_LINE_COLUMNS = (
  *("salary_run_employee_id", "item_type", "description", "quantity", "unit_price", "amount"),
  *("is_taxable", "is_avgift_basis", "is_vacation_basis", "is_gross_deduction", "is_net_deduction"),
  *("account_number", "sort_order", "one_off_tax_percent", "vacation_category", "vacation_saved_year"),
)


async def _add_line(ctx: OperationContext, input_: Fields, /, *, dry_run: bool) -> OperationOutcome:
  ids = {"salary_run_id": input_["salary_run_id"], "employee_id": input_["employee_id"]}
  result = await create_payslip_line(
    ctx.session,
    company_id=ctx.company_id,
    salary_run_id=ids["salary_run_id"],
    target={"employeeId": ids["employee_id"]},
    body={key: value for key, value in input_.items() if key not in ids},
    dry_run=dry_run,
  )
  if not result["ok"]:
    return _failed(result)
  row = result["data"]
  line = {**ids, **{key: row[key] for key in _LINE_COLUMNS}}
  if row.get("settles_variable_vacation_pay") is True:
    line["settles_variable_vacation_pay"] = True
  if dry_run:
    return _preview({**line, "note": "Tax and totals include the line only after the run is recalculated (gnubok_calculate_salary_run)."})
  return _data({"salary_line_item_id": row["id"], **line}, created=True)


def _line_title(input_: Fields, _preview: Fields | None = None, /) -> str:
  if is_text_row(input_):
    # A text row has no amount: its words name it.
    return f'Lägg till lönebeskedsrad: Textrad "{normalize_text_row(input_.get("description") or "")}"'
  label = f"Lägg till lönebeskedsrad: {input_['description']}"
  if input_.get("settles_variable_vacation_pay") is True:
    # The approver confirms the kollektivavtal with this approval.
    label += ", semesterlön rörliga lönedelar enligt centralt kollektivavtal"
  amount = input_.get("amount")
  return label if amount is None or not isfinite(amount) else f"{label} ({js_number(round_ore_double(to_double(amount)))} kr)"


async def _delete_line(ctx: OperationContext, input_: Fields, /, *, dry_run: bool) -> OperationOutcome:
  ids = {"salary_run_id": input_["salary_run_id"], "salary_line_item_id": input_["salary_line_item_id"]}
  result = await delete_payslip_line(
    ctx.session, company_id=ctx.company_id, salary_run_id=ids["salary_run_id"], line_id=ids["salary_line_item_id"], dry_run=dry_run
  )
  if not result["ok"]:
    return _failed(result)
  if dry_run:
    note = "A line the calculation derives (absence, OB, benefit, recurring line) comes back at the next calculation."
    return _preview({**ids, "would_delete": True, "note": note})
  return _data({**ids, "deleted": True})


def _correction_failed(run_id: str, result: CorrectSalaryRunResult) -> OperationOutcome:
  """A refusal passes its code through. A failure after the first storno is a partial commit: those storno verifikat are live and
  immutable, so the approval must land as failed_partial with their ids, not as a clean rejection (#842). The service resumes where it
  stopped, so staging the correction again finishes the job."""
  if result.code not in ("DB_ERROR", "REVERSAL_FAILED"):
    return OperationOutcome(ok=False, code=result.code, details=result.details or None)
  error = result.error
  if result.code == "DB_ERROR":
    # A failed roster copy removes the half-copied draft again, so both stages leave entries reversed and no correction run.
    if result.stage in ("insert_correction_run", "copy_roster"):
      error = PartialCommitError(
        f"The salary run's verifikat are reversed and the run is marked corrected, but the correction run was not created: {db_message(error)}. Stage gnubok_correct_salary_run again to create it; nothing is reversed twice.",
        {"corrected_salary_run_id": run_id},
        error,
      )
  else:
    reversed_ids, remaining = result.details["reversed_entry_ids"], result.details["remaining_entry_ids"]
    # Nothing posted yet (e.g. PERIOD_LOCKED on the first storno): a clean failure that carries the bookkeeping error as it is.
    if reversed_ids:
      total = len(reversed_ids) + 1 + len(remaining)
      error = PartialCommitError(
        f"The salary run correction stopped after reversing {len(reversed_ids)} of {total} verifikat: {db_message(error)}. The run is still booked. Fix the cause and stage gnubok_correct_salary_run again: it skips the verifikat already reversed.",
        {f"reversed_journal_entry_id_{n}": entry_id for n, entry_id in enumerate(reversed_ids, 1)},
        error,
      )
  return OperationOutcome(ok=False, code="UNKNOWN_ERROR", error=error)


async def _correct(ctx: OperationContext, input_: Fields, /, *, dry_run: bool) -> OperationOutcome:
  run_id = input_["salary_run_id"]
  result = await correct_salary_run(ctx.session, company_id=ctx.company_id, user_id=ctx.user_id, run_id=run_id, dry_run=dry_run)
  if not result.ok:
    return _correction_failed(run_id, result)

  if result.preview is not None:
    original = result.preview["original_run"]
    return _preview(
      {
        "salary_run_id": run_id,
        "period_year": original["period_year"],
        "period_month": original["period_month"],
        "payment_date": original["payment_date"],
        "would_change_status_from": original["status"],
        "would_change_status_to": "corrected",
        "resumes_earlier_correction": original["status"] == "corrected",
        "would_reverse_entry_ids": result.preview["entries_to_reverse"],
        "would_create_correction_run": result.preview["correction_run"],
        "note": "Each verifikat in would_reverse_entry_ids gets a storno verifikat on its own date, the payslip links emailed for the run stop working, and the new draft gets the roster and lines. File the AGI for the period again once the correction run is booked.",
      }
    )

  for warning in result.warnings:
    ctx.log.warning("salary run correction warning", salaryRunId=run_id, message=warning)
  run = result.correction_run or {}
  return _data(
    {
      "original_run_id": result.original_run_id,
      "original_status": "corrected",
      "correction_run": {
        "salary_run_id": run["id"],
        "period_year": run["period_year"],
        "period_month": run["period_month"],
        "payment_date": run["payment_date"],
        "status": "draft",
        "is_correction": True,
        "corrects_run_id": result.original_run_id,
        "deviation_period_start": run.get("deviation_period_start"),
        "deviation_period_end": run.get("deviation_period_end"),
      },
      "reversed_entry_ids": result.reversed_entry_ids,
      "warnings": result.warnings,
    }
  )


async def _mark_paid(ctx: OperationContext, input_: Fields, /, *, dry_run: bool) -> OperationOutcome:
  result = await mark_salary_run_paid(
    ctx.session,
    company_id=ctx.company_id,
    salary_run_id=input_["salary_run_id"],
    dry_run=dry_run,
    confirm_payment_date_ahead=input_.get("confirm_payment_date_ahead") is True,
  )
  if not result["ok"]:
    return _failed(result)
  if result.get("dryRun"):
    return _preview(result["preview"])
  return _data({"salary_run_id": result["data"]["id"], "status": "paid", "paid_at": result["data"]["paid_at"]})


SALARY_RUNS_LIST = Operation(
  id="salary-runs.list",
  kind="read",
  scope="payroll:read",
  risk="low",
  reversible=False,
  docs=OperationDocs(
    summary="List the company's salary runs (lönekörningar) with their status and totals.",
    description="Returns salary runs oldest first with their lifecycle status (draft, review, approved, paid, booked, corrected), payment date, avvikelseperiod and totals. Filter by period_year, period_month or status. Cursor pagination: pass next_cursor back as cursor; it is null on the last page.",
    use_when="Finding the salary_run_id of a period before any other payroll tool (calculate, add a payslip line, book, correct), finding the open draft, or checking which months are booked.",
    do_not_use_for="One run's employees and calculation (gnubok_get_salary_run), one employee's payslip (gnubok_get_payslip) or the yearly lönejournal (gnubok_get_salary_journal).",
    pitfalls=(
      "A company has at most one live run per period_year and period_month. A corrected run and its correction run share the period; the correction run is the live one.",
      "Totals are 0 until the run is calculated (gnubok_calculate_salary_run).",
      "Oldest first: to find the current run, filter by period_year and period_month, or by status draft, instead of paging to the end.",
      "The page is in salary_runs with next_cursor; a cursor that no longer decodes starts from the first page.",
    ),
    example={
      "request": {"period_month": 5, "period_year": 2026},
      "response": {
        "data": {
          "next_cursor": None,
          "salary_runs": [
            {
              "payment_date": "2026-05-25",
              "period_month": 5,
              "period_year": 2026,
              "salary_run_id": "run_a8f1…",
              "status": "draft",
              "total_gross": 0,
              "total_net": 0,
              "voucher_series": "L",
            }
          ],
        },
        "meta": _META,
      },
    },
  ),
  input=SalaryRunsInput,
  output=SalaryRunsOutput,
  mcp=OperationMcpBinding(
    name="gnubok_list_salary_runs",
    title="List Salary Runs",
    description="List salary runs (lönekörningar) oldest first: status (draft, review, approved, paid, booked, corrected), payment date and totals. Filter by period_year, period_month or status to find a salary_run_id; paginate with cursor = next_cursor.",
    keywords=(
      "lönekörningar",
      "lönekörning",
      "lista lönekörningar",
      "löneperiod",
      "lönemånad",
      "löneutbetalning",
      "löner",
    ),
  ),
  run=_list,
)

SALARY_RUNS_EMPLOYEES_ADD = Operation(
  id="salary-runs.employees.add",
  kind="write",
  scope="payroll:write",
  risk="medium",
  reversible=True,
  docs=OperationDocs(
    summary="Add an employee to a draft salary run.",
    description="Attaches an active employee to a draft run: takes a snapshot of their pay configuration (salary type, monthly salary, sysselsättningsgrad, tax table and column) onto the run and seeds the base salary line (Grundlön, or Timlön from hours_worked for an hourly employee). Recalculate the run afterwards. Dry-runnable: the preview is the snapshot the run would take.",
    use_when="The run lacks an employee: hired after the run was created, or removed by mistake. Creating a run (gnubok_create_salary_run) already adds every active employee.",
    do_not_use_for="Changing this month's pay for an employee already on the run (gnubok_set_run_salary) or the employee's standard pay (gnubok_update_employee).",
    pitfalls=(
      "Draft runs only: SALARY_RUN_EMPLOYEES_NOT_DRAFT once the run has advanced; gnubok_revert_salary_run brings a run in review back to draft.",
      "An employee already on the run is refused with SALARY_RUN_EMPLOYEE_DUPLICATE (details.salary_run_employee_id).",
      "The snapshot freezes salary, degree and tax table when the employee is added: later edits to the employee do not reach this run. Removing and adding again retakes it.",
      "An inactive or unknown employee answers EMPLOYEE_NOT_FOUND.",
      "Tax and totals include the employee only after gnubok_calculate_salary_run.",
    ),
    example={
      "request": {"employee_id": "emp_77b2…", "salary_run_id": "run_a8f1…"},
      "response": {
        "data": {
          "employee_id": "emp_77b2…",
          "employment_degree": 100,
          "hours_worked": None,
          "monthly_salary": 35000,
          "salary_run_employee_id": "sre_a8f1…",
          "salary_run_id": "run_a8f1…",
          "salary_type": "monthly",
          "tax_column": 1,
          "tax_table_number": 33,
        },
        "meta": _META,
      },
    },
  ),
  input=AddRunEmployeeInput,
  output=RunEmployeeAddedOutput,
  error_codes=(
    "SALARY_RUN_NOT_FOUND",
    "SALARY_RUN_EMPLOYEES_NOT_DRAFT",
    "EMPLOYEE_NOT_FOUND",
    "SALARY_RUN_EMPLOYEE_DUPLICATE",
  ),
  mcp=OperationMcpBinding(
    name="gnubok_add_salary_run_employee",
    title="Add Employee To Salary Run",
    description="Stage adding an active employee to a draft salary run: snapshots their salary, degree and tax table and seeds the Grundlön or Timlön line (pass hours_worked for hourly staff). Creating a run already adds every active employee. Recalculate afterwards.",
    keywords=(
      "lägg till anställd",
      "anställd i lönekörning",
      "ny anställd lönekörning",
      "saknas i lönekörningen",
      "timlön timmar",
    ),
    stage=OperationStage(pending_type="add_salary_run_employee", title=fixed_title("Lägg till anställd i lönekörningen")),
  ),
  run=_add_employee,
)

SALARY_RUNS_EMPLOYEES_REMOVE = Operation(
  id="salary-runs.employees.remove",
  kind="write",
  scope="payroll:write",
  risk="medium",
  reversible=True,
  docs=OperationDocs(
    summary="Remove an employee from a draft salary run.",
    description="Detaches the employee from a draft run and deletes their payslip lines in it, manual ones included. The employee record is untouched: this only changes who the run pays. Dry-runnable.",
    use_when="An employee should not be paid this period (unpaid leave all month, employment ended) but was added when the run was created.",
    do_not_use_for="Ending the employment (employment_end with gnubok_update_employee). A month without pay that should still be on record: keep the employee with this month's salary 0 (gnubok_set_run_salary) for a nollkörning.",
    pitfalls=(
      "Draft runs only: SALARY_RUN_EMPLOYEES_NOT_DRAFT once the run has advanced; gnubok_revert_salary_run brings a run in review back to draft.",
      "Deletes every line of the employee on this run, manual ones included; adding the employee back retakes the pay snapshot but not those lines.",
      "An employee who is not on the run answers SALARY_RUN_EMPLOYEE_NOT_FOUND.",
      "Late days from an earlier, already paid period carried to this run (carried_to_run_id) answer SALARY_RUN_EMPLOYEE_HAS_LATE_DAYS: no other run deducts them, so delete those days first.",
      "Recalculate the run afterwards (gnubok_calculate_salary_run) so the totals drop the employee.",
    ),
    example={
      "request": {"employee_id": "emp_77b2…", "salary_run_id": "run_a8f1…"},
      "response": {"data": {"employee_id": "emp_77b2…", "removed": True, "salary_run_id": "run_a8f1…"}, "meta": _META},
    },
  ),
  input=RunEmployeeInput,
  output=RunEmployeeRemovedOutput,
  error_codes=(
    "SALARY_RUN_NOT_FOUND",
    "SALARY_RUN_EMPLOYEES_NOT_DRAFT",
    "SALARY_RUN_EMPLOYEE_NOT_FOUND",
    "SALARY_RUN_EMPLOYEE_HAS_LATE_DAYS",
  ),
  mcp=OperationMcpBinding(
    name="gnubok_remove_salary_run_employee",
    title="Remove Employee From Salary Run",
    description="Stage removing an employee from a draft salary run together with all their payslip lines on it, manual ones included. The employee record is untouched. For a month without pay on record, set this month's salary to 0 instead. Recalculate afterwards.",
    keywords=(
      "ta bort anställd",
      "ta bort från lönekörning",
      "ingen lön denna månad",
      "tjänstledig hela månaden",
    ),
    stage=OperationStage(pending_type="remove_salary_run_employee", title=fixed_title("Ta bort anställd från lönekörningen")),
  ),
  run=_remove_employee,
)

SALARY_RUNS_LINES_CREATE = Operation(
  id="salary-runs.lines.create",
  kind="write",
  scope="payroll:write",
  risk="medium",
  reversible=True,
  docs=OperationDocs(
    summary="Add a payslip line for one employee on a draft salary run.",
    description="Creates a payslip line (bonus, provision, övertid, traktamente, milersättning, bruttolöneavdrag, nettolöneavdrag, förskott, förmån, semesterdagar or a text row) for one employee on a draft run. account_number is an override: omitted, the line books on the default resolved at booking. Amounts are rounded to whole öre, and every line but a text row needs a non-zero amount (a vacation line may carry only its days). The row's flags (is_taxable, is_avgift_basis, is_vacation_basis, is_gross_deduction, is_net_deduction) follow from item_type and come back in the answer. A text row (item_type text, Textrad) carries words only: no amount, quantity or unit_price and no account, so it explains the payslip without reaching tax, AGI or the booking. one_off_tax_percent (engångsskatt) taxes the line at that verified flat percentage instead of the monthly table; allowed on a positive taxable bonus, commission, other, correction or semesterersattning line. A vacation line (item_type vacation, quantity = days) may carry vacation_category to say which days are taken: paid (Betalda, the default), extra_paid (Extra betalda), saved (Sparade, optionally one origin year in vacation_saved_year), unpaid (Obetalda) or advance (Förskott). Tax and totals change only when the run is recalculated. Dry-runnable: the preview is the line as it would be stored.",
    use_when="A one-off pay component before calculating: a bonus or provision, övertid, traktamente or milersättning, a deduction or förskott, or vacation days taken. Words on this payslip without money (how the salary is built up): item_type text. A bonus or final-settlement semesterersättning that Skatteverket taxes as an engångsbelopp: send one_off_tax_percent with the percentage you verified for the employee.",
    do_not_use_for="This month's base salary (gnubok_set_run_salary: the calculation rebuilds the Grundlön line), absence (gnubok_register_absence: the calculation derives sick, VAB and parental lines), utlägg (gnubok_attach_salary_expense_claims links the claim so booking settles it) or changing a line (gnubok_update_payslip_line).",
    pitfalls=(
      "Draft runs only: SALARY_RUN_LINE_NOT_DRAFT once the run has advanced; gnubok_revert_salary_run brings a run in review back to draft. The employee must be on the run, otherwise SALARY_RUN_EMPLOYEE_NOT_FOUND.",
      "The calculation owns every sick_*, vab, parental_leave, unpaid_leave, overtime_50, overtime_100 and ob_* line (it rebuilds them from registered absence and from worked hours under the company's OB and övertid rules), so those types are refused with SALARY_LINE_CALCULATED. Put a one-off övertid amount on item_type overtime and a one-off OB amount on item_type other.",
      "The flags follow from item_type, so a row means the same whichever door wrote it: there are none to send, and the answer states them. Pay (bonus, commission, overtime, other, correction) is taxed, in the avgiftsunderlag and semestergrundande. Taxed but not semestergrundande: skattepliktig traktamente or milersättning, förmån, semesterersättning, vacation. Skattefri traktamente or milersättning reaches none of the three.",
      "A bruttolöneavdrag carries a negative amount, a positive one is refused with VALIDATION_ERROR: pay handed back is a correction line. A nettolöneavdrag withholds at a negative amount and repays the employee at a positive one, and the calculation warns about a repayment. A skattefri ersättning or a förmån is positive, a negative one is refused.",
      "A 0 kr line is refused with VALIDATION_ERROR (details.field amount), also when the amount rounds to 0 at whole öre: every line but a text row needs a non-zero amount, except a vacation line carrying its days in quantity. For words without money use item_type text.",
      "A text row (item_type text): description is the whole row, at most 200 characters, line breaks become spaces. Omit amount (0 is accepted), quantity and unit_price, otherwise VALIDATION_ERROR. account_number is ignored: the row is stored with no account. A standing text on every payslip is a recurring line (gnubok_add_employee_recurring_line).",
      "account_number is an override only: omit it and the line stores null and books on the account the booking resolves from item_type, the employee's employment_type and personnel_category (a company owner's bonus on \"7220\", an arbetare's on \"7010\", a tjänsteman's on \"7210\").",
      "one_off_tax_percent is the percentage YOU verified against Skatteverket's engångsbelopp table for the employee's yearly income; it is never estimated. It is refused (VALIDATION_ERROR) on deductions, benefits, non-taxable rows and non-positive amounts. A valid jämkning decision on the employee overrides it. Equal percentages are summed before the öre are dropped, so splitting one bonus over two rows never changes the withholding.",
      "vacation_category is only valid on item_type vacation (VALIDATION_ERROR otherwise) and vacation_saved_year only with category saved. Omitted category = paid. The vacation ledger splits the booked run's days by category: saved consumes the named origin year, or the oldest saved year first when omitted; unpaid and advance consume their own pools.",
      "A vacation line with days and no amount is priced by the calculation from the employee's vacation rule, on rows of its own (calculation_source vacation_pay, never edited by hand): sammalöneregeln a semestertillägg per paid day, procentregeln a semesterlöneavdrag plus the semesterlön from the previous year's payslips, unpaid days a deduction, advance days nothing. An amount on the line replaces that and is paid as entered: send one only when the agreement prices the days differently. A procentregeln base Fortknox does not hold refuses the calculation with SALARY_RUN_VACATION_PAY_UNDETERMINED.",
      "Under sammalöneregeln the semesterlön of the variable pay (övertid, OB, bonus, provision) is accrued every run and paid after the semesterår by the calculation itself. A semesterersattning line does not change that unless it carries settles_variable_vacation_pay: true, which is the user's confirmation that a central kollektivavtal lets that semesterlön be paid with the salary (Semesterlagen 2 a § andra stycket); ask the user, never assume it. The line then counts as already paid: it lowers the accrual and the payout after the semesterår. Only on a positive semesterersattning line of an employee on sammalöneregeln (VALIDATION_ERROR otherwise), and on the same payslip as the variable pay it is for: gnubok_calculate_salary_run refuses with SALARY_RUN_VARIABLE_VACATION_PAY_WITH_SALARY_INVALID when it is more than that payslip's own variable pay earns. The confirmation is logged, and it cannot be changed by an update: delete the line and add it again.",
      "Adding a line does not recompute tax or totals: run gnubok_calculate_salary_run afterwards. Until then the calculation is stale, and approval and booking refuse the run.",
    ),
    example={
      "request": {
        "amount": 5000,
        "description": "Kvartalsbonus Q2",
        "employee_id": "emp_77b2…",
        "item_type": "bonus",
        "one_off_tax_percent": 30,
        "salary_run_id": "run_a8f1…",
      },
      "response": {
        "data": {
          "account_number": None,
          "amount": 5000,
          "description": "Kvartalsbonus Q2",
          "employee_id": "emp_77b2…",
          "item_type": "bonus",
          "one_off_tax_percent": 30,
          "salary_line_item_id": "sli_31c9…",
          "salary_run_id": "run_a8f1…",
        },
        "meta": _META,
      },
    },
  ),
  input=AddPayslipLineInput,
  output=PayslipLineOutput,
  error_codes=(
    "SALARY_RUN_NOT_FOUND",
    "SALARY_RUN_LINE_NOT_DRAFT",
    "SALARY_RUN_EMPLOYEE_NOT_FOUND",
    "VALIDATION_ERROR",
    "SALARY_LINE_CALCULATED",
  ),
  mcp=OperationMcpBinding(
    name="gnubok_add_payslip_line",
    title="Add Payslip Line",
    description="Stage a payslip line on a draft salary run: bonus, provision, övertid, traktamente, milersättning, avdrag, förskott, a one-off förmån (kostförmån), semesterdagar or text. Deductions negative; 0 kr, absence and OB types refused. Recalculate after.",
    keywords=(
      "lönerad",
      "lönebeskedsrad",
      "lönetillägg",
      "bonus",
      "provision",
      "övertid",
      "ob-tillägg",
      "traktamente",
      "milersättning",
      "löneavdrag",
      "bruttolöneavdrag",
      "nettolöneavdrag",
      "förskott",
      "semesterdagar",
      "engångsskatt",
      "textrad",
      "kostförmån",
      "förmån",
      "lägg till rad",
    ),
    stage=OperationStage(pending_type="add_payslip_line", title=_line_title),
  ),
  run=_add_line,
)

SALARY_RUNS_LINES_DELETE = Operation(
  id="salary-runs.lines.delete",
  kind="write",
  scope="payroll:write",
  risk="medium",
  reversible=False,
  docs=OperationDocs(
    summary="Delete a payslip line from a draft salary run.",
    description="Removes one payslip line while the run is a draft. Lines the calculation derives (absence, OB and övertid from worked hours, registered benefits, recurring lines) come back at the next calculation: change their source instead. Dry-runnable.",
    use_when="A manual line (bonus, deduction, traktamente) was added by mistake and the run is still a draft.",
    do_not_use_for="Changing a line (gnubok_update_payslip_line), removing an employee from the run (gnubok_remove_salary_run_employee), or suppressing a derived line (fix the absence, worked hours, benefit or recurring line behind it).",
    pitfalls=(
      "Draft runs only: SALARY_RUN_LINE_NOT_DRAFT once the run has advanced; gnubok_revert_salary_run brings a run in review back to draft.",
      "A salary_line_item_id from another run answers SALARY_LINE_NOT_FOUND. The ids are in gnubok_get_payslip (line_items[].salary_line_item_id).",
      "A line the calculation derives (absence, Övertid 50/100 % and OB rows, förmån and recurring-line rows, the engine's semesterersättning and öresavrundning rows) answers SALARY_LINE_CALCULATED: the next calculation would bring it back. Change the source: gnubok_delete_absence, gnubok_set_worked_days, the förmån or the recurring line.",
      "Deleting an utlägg line that gnubok_attach_salary_expense_claims added leaves the claim open: attach it again or repay it another way.",
      "Recalculate the run afterwards (gnubok_calculate_salary_run).",
    ),
    example={
      "request": {"salary_line_item_id": "sli_31c9…", "salary_run_id": "run_a8f1…"},
      "response": {"data": {"deleted": True, "salary_line_item_id": "sli_31c9…", "salary_run_id": "run_a8f1…"}, "meta": _META},
    },
  ),
  input=DeletePayslipLineInput,
  output=PayslipLineDeletedOutput,
  error_codes=(
    "SALARY_RUN_NOT_FOUND",
    "SALARY_RUN_LINE_NOT_DRAFT",
    "SALARY_LINE_NOT_FOUND",
    "SALARY_LINE_CALCULATED",
  ),
  mcp=OperationMcpBinding(
    name="gnubok_delete_payslip_line",
    title="Delete Payslip Line",
    description="Stage deleting one payslip line from a draft salary run (salary_line_item_id from gnubok_get_payslip). Lines the calculation derives (absence, OB, benefits, recurring lines) are refused: change their source. To change a line, use gnubok_update_payslip_line.",
    keywords=(
      "ta bort lönerad",
      "radera lönebeskedsrad",
      "ta bort bonus",
      "ta bort avdrag",
      "fel lönerad",
    ),
    stage=OperationStage(pending_type="delete_payslip_line", title=fixed_title("Ta bort lönebeskedsrad")),
  ),
  run=_delete_line,
)

SALARY_RUNS_CORRECT = Operation(
  id="salary-runs.correct",
  kind="write",
  scope="payroll:write",
  risk="high",
  reversible=False,
  docs=OperationDocs(
    summary="Correct a booked salary run (rättelsekörning): storno its verifikat and open a new draft for the same period.",
    description="Per Bokföringslagen 5 kap 5 § a booked salary run is never edited: this reverses every verifikat the run posted (salary, arbetsgivaravgifter, semesterlöneskuld, pension) with storno entries, marks the original corrected, revokes the payslip links that were emailed for it, and creates a new draft run for the same period (is_correction, corrects_run_id pointing back) with the roster and payslip lines copied, so the operator edits a populated draft. Dry-runnable: the preview names the verifikat that would be reversed and the draft that would be created.",
    use_when="A booked month turns out wrong: a missing line, a wrong salary, a benefit that was not on the payslip. Correct first, then edit the correction run's lines and take it through calculate, approve and book, and file the AGI again.",
    do_not_use_for="A run that is not booked: nothing is posted, so change it in place (a draft directly, a run in review after gnubok_revert_salary_run, an approved run after gnubok_unapprove_salary_run and then the revert). One verifikat outside the salary flow (gnubok_correct_entry). Re-sending payslips without changing amounts (gnubok_send_payslips).",
    pitfalls=(
      "Only a booked run: any other status is refused with SALARY_RUN_CORRECT_NOT_BOOKED (details.current_status).",
      "Nothing is edited or deleted: each of the run's verifikat gets a storno verifikat in the same series on the original date, so a locked period stops the correction with PERIOD_LOCKED before anything is written.",
      "The correction run is a draft with the roster and lines copied; this posts nothing for it. Edit it (gnubok_add_payslip_line, gnubok_update_payslip_line, gnubok_set_run_salary), then gnubok_calculate_salary_run and gnubok_book_salary_run.",
      "A run that is already corrected is refused with SALARY_RUN_ALREADY_CORRECTED and details.correction_run_id: continue in that run.",
      "The original's emailed payslip links stop working at once; send the correction run's payslips when it is approved.",
      "File the AGI for the period again after the correction run is booked (gnubok_generate_agi): Skatteverket gets the corrected figures, not a difference.",
      "If a storno fails after others were posted, approval ends failed_partial and names the verifikat already reversed; the run stays booked. Fix the cause and stage the correction again: it skips what is already reversed.",
    ),
    example={
      "request": {"salary_run_id": "run_a8f1…"},
      "response": {
        "data": {
          "correction_run": {
            "corrects_run_id": "run_a8f1…",
            "deviation_period_end": "2026-04-30",
            "deviation_period_start": "2026-04-01",
            "is_correction": True,
            "payment_date": "2026-05-25",
            "period_month": 5,
            "period_year": 2026,
            "salary_run_id": "run_c0rr…",
            "status": "draft",
          },
          "original_run_id": "run_a8f1…",
          "original_status": "corrected",
          "reversed_entry_ids": ["je_salary…", "je_avg…", "je_vac…"],
          "warnings": [],
        },
        "meta": _META,
      },
    },
  ),
  input=CorrectRunInput,
  output=SalaryRunCorrectedOutput,
  error_codes=(
    "SALARY_RUN_NOT_FOUND",
    "SALARY_RUN_CORRECT_NOT_BOOKED",
    "SALARY_RUN_ALREADY_CORRECTED",
    "PERIOD_LOCKED",
    "CANNOT_REVERSE_NON_POSTED",
  ),
  mcp=OperationMcpBinding(
    name="gnubok_correct_salary_run",
    title="Correct Booked Salary Run",
    description="Stage a rättelsekörning for a booked salary run: storno of every verifikat it posted, the run marked corrected and a new draft for the same period with its roster and lines copied. Then edit, calculate and book the draft and file the AGI again.",
    keywords=(
      "rättelsekörning",
      "rätta lönekörning",
      "korrigera lönekörning",
      "korrigeringskörning",
      "fel i lönen",
      "storno lön",
      "ändra bokförd lön",
    ),
    stage=OperationStage(pending_type="correct_salary_run", title=fixed_title("Rätta bokförd lönekörning (storno och ny korrigeringskörning)")),
  ),
  run=_correct,
)

SALARY_RUNS_MARK_PAID = Operation(
  id="salary-runs.mark-paid",
  kind="write",
  scope="payroll:write",
  risk="medium",
  reversible=False,
  docs=OperationDocs(
    summary="Mark an approved salary run as paid, without booking it.",
    description="Moves a salary run from approved to paid and stamps paid_at with the server time. It records that the net pay went out: it makes no payment and posts no verifikat. gnubok_book_salary_run marks an approved run paid on its way to booked, so this is only needed when the payment should be on record before the run is booked. Dry-runnable.",
    use_when="The salaries went out (a bank transfer, or the payment file uploaded in the bank) and the run is approved, but booking waits, e.g. for the bank statement.",
    do_not_use_for="Paying the salaries (the transfer or the payment file in the bank). Booking the run: gnubok_book_salary_run marks it paid on the way, so call it directly. Undoing a payment: nothing moves a run back from paid; once booked, gnubok_correct_salary_run corrects it.",
    pitfalls=(
      "Only an approved run: any other status is refused with SALARY_RUN_MARK_PAID_NOT_APPROVED (details.current_status); a run that moved on meanwhile answers details.reason race.",
      "paid_at is the server time when the operation is approved; a payment date cannot be supplied.",
      "Paid is one-way: there is no unpaid step, and an approval recall (gnubok_unapprove_salary_run) refuses a paid run.",
      "A run that pays out with a payment_date after today is refused with SALARY_RUN_PAYMENT_DATE_AHEAD_UNCONFIRMED unless confirm_payment_date_ahead is true. Ask the user first: confirm only when the salaries have gone out or the payment is scheduled in the bank.",
    ),
    example={
      "request": {"salary_run_id": "run_a8f1…"},
      "response": {"data": {"paid_at": "2026-05-25T08:00:00Z", "salary_run_id": "run_a8f1…", "status": "paid"}, "meta": _META},
    },
  ),
  input=MarkPaidInput,
  output=RunPaidOutput,
  error_codes=(
    "SALARY_RUN_NOT_FOUND",
    "SALARY_RUN_MARK_PAID_NOT_APPROVED",
    "SALARY_RUN_PAYMENT_DATE_AHEAD_UNCONFIRMED",
  ),
  mcp=OperationMcpBinding(
    name="gnubok_mark_salary_run_paid",
    title="Mark Salary Run Paid",
    description="Stage marking an approved salary run as paid once the salaries went out; paid_at is the approval time. Posts nothing and pays nothing. Not needed before booking: gnubok_book_salary_run marks an approved run paid on its way to booked.",
    keywords=(
      "markera utbetald",
      "lön utbetald",
      "lönen betald",
      "betald lönekörning",
      "utbetalning genomförd",
    ),
    stage=OperationStage(pending_type="mark_salary_run_paid", title=fixed_title("Markera lönekörningen som utbetald")),
  ),
  run=_mark_paid,
)

SALARY_RUN_STRUCTURE_OPERATIONS = (
  SALARY_RUNS_LIST,
  SALARY_RUNS_EMPLOYEES_ADD,
  SALARY_RUNS_EMPLOYEES_REMOVE,
  SALARY_RUNS_LINES_CREATE,
  SALARY_RUNS_LINES_DELETE,
  SALARY_RUNS_CORRECT,
  SALARY_RUNS_MARK_PAID,
)
