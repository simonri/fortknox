"""The salary-run calculation (port of src/lib/salary/run-calculation.ts, ported early by salary.api.01, at f55bc8614
since salary.delta.08).

The dashboard's POST /salary/runs/{id}/calculate and the v1 calculate route share it: load the year's config, the
roster and the tax tables, derive the absence, benefit, recurring, worked-hour, shift-premium and vacation-pay rows,
run the engine per employee, then write the line items, the roster results, the run totals and the frozen
calculation_params. Strict: the first per-employee failure aborts with a structured result, so a half-calculated run
never advances (BFL 5 kap). The run's status is not changed here; the routes layer the transition on top.

The inputs are read once per run, every employee is priced in memory, and only then are the derived rows written: one
delete per kind of derived row, one insert for all of them, one update per roster row with only the computed columns.
A refusal therefore writes nothing.

Every statement runs in its own savepoint (api.accounts.ops.attempt) and answers `{data, error}` as the TS's
supabase-js calls did; the one write whose error the TS ignored (the Grundlön display amount) ignores it here too.
Amounts are the TS's doubles.
"""

from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import date, timedelta
from typing import Any

from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession

from api.common.js_error import database_error_fields, js_str
from api.common.js_json import js_number
from api.common.zod import safe_parse, zod_output
from api.money import js_math_round, round_ore_double, to_double
from api.salary.base_salary_line import refresh_run_employee_salary_type, run_monthly_salary_for
from api.salary.benefit_payments import (
  benefit_payment_refusal_details,
  collect_described_lines,
  describe_double_benefit_adjustments,
  double_benefit_adjustment_warning,
  resolve_taxable_benefits,
)
from api.salary.calculated_line_items import DERIVED_ABSENCE_TYPES, DERIVED_PREMIUM_TYPES, VACATION_COMPENSATION_SOURCE, VACATION_PAY_SOURCE, is_calculated_line
from api.salary.calculation_engine import calculate_salary, monthly_base_salary
from api.salary.calculation_policy import SalaryCalculationPolicySchema
from api.salary.derive_absence_line_items import AbsenceInputError, EmployeeAbsenceRows, derive_employee_absence, load_run_absence
from api.salary.deviation_period import month_window, run_deviation_window
from api.salary.effective_figures import effective_row
from api.salary.late_days import describe_late_dates, is_hand_deduction_line, late_day_reader_run_ids, late_days_suffix, register_row_read_by_run
from api.salary.line_item_roles import is_base_salary_display_line, payslip_line_flags
from api.salary.one_off_tax import validate_one_off_tax_line
from api.salary.payroll_config import PayrollConfigMissingError, load_payroll_config, serialize_payroll_config
from api.salary.regional_support import REGIONAL_SUPPORT_PARAM
from api.salary.rows import attempt, insert_many_returning, json_row, json_rows, update_returning
from api.salary.shift_premium_engine import compute_premium_lines, premium_pay_basis
from api.salary.tax_tables import TaxTableUnavailableError, fetch_all_tax_table_rates_for_run
from api.salary.text_rows import RECURRING_TEXT_SORT_ORDER, is_text_row
from api.salary.vacation_days_pay import (
  ProcentregelnBasisPayslip,
  VacationPayReason,
  derive_vacation_days_pay,
  load_procentregeln_basis_payslips,
  paid_like_days_off,
  procentregeln_day_value,
  vacation_days_off,
)
from api.salary.vacation_liability_method import VACATION_LIABILITY_METHOD_PARAM, vacation_liability_method_from
from api.salary.vacation_net_days import paid_days_per_day_off
from api.salary.vacation_pay_rate import resolve_vacation_pay_rate
from api.salary.vacation_year import get_vacation_year_bounds, get_vacation_year_start
from api.salary.variable_vacation_pay import (
  VariablePayRun,
  load_variable_pay_runs,
  paid_with_salary_issue,
  paid_with_salary_issue_message,
  payslip_variable_vacation_pay,
  previous_vacation_year_start,
  sammalone_variable_pay,
  vacation_year_label,
  variable_vacation_paid_with_salary,
)
from api.salary.vaxa_stod import vaxa_stod_refund_warning
from api.salary.work_schedule import daily_divisor, degree_adjusted_monthly_salary, scheduled_hours_per_day
from api.salary.ytd import compute_prior_ytd, load_opening_balances

# Benefit type -> line item type of the derived benefit rows.
BENEFIT_TYPE_TO_LINE_ITEM = {
  "bike": "benefit_bike",
  "car": "benefit_car",
  "meals": "benefit_meals",
  "housing": "benefit_housing",
  "wellness": "benefit_wellness",
  "other": "benefit_other",
}

# The absence type a derived absence line prices. A karensavdrag names the first day of its sjuklöneperiod, which says
# which period it belongs to, so it never names late dates (they may be another period's).
_ABSENCE_TYPE_OF_LINE = {"sick_day2_14": "sick", "sick_day15_plus": "sick", "vab": "vab", "parental_leave": "parental", "unpaid_leave": "unpaid_leave"}


@dataclass
class RunSalaryCalculationResult:
  ok: bool
  run: dict[str, Any] | None = None
  warnings: list[str] = field(default_factory=list)
  code: str | None = None
  details: Any = None
  status: int | None = None
  # A refusal that names the employee and the fix in its own words replaces the registry's sentence.
  message_sv: str | None = None
  message_en: str | None = None


def _fail(code: str, details: Any = None, status: int | None = None) -> RunSalaryCalculationResult:
  return RunSalaryCalculationResult(ok=False, code=code, details=details, status=status)


def _db_error(error: Any) -> RunSalaryCalculationResult:
  return _fail("DATABASE_ERROR", database_error_fields(error))


def _num(value: Any) -> float:
  return to_double(value) if value is not None else 0.0


def _r(x: float) -> float:
  return js_math_round(x * 100) / 100


class _Refused(Exception):
  """The calculation stops here with a structured failure."""

  def __init__(self, result: RunSalaryCalculationResult) -> None:
    super().__init__(result.code)
    self.result = result


def _engine_line(row: Mapping[str, Any]) -> dict[str, Any]:
  """A payslip row as the engine takes it."""
  return {
    "itemType": row["item_type"],
    "amount": row["amount"],
    "isTaxable": row["is_taxable"],
    "isAvgiftBasis": row["is_avgift_basis"],
    "isVacationBasis": row["is_vacation_basis"],
    "isGrossDeduction": row["is_gross_deduction"],
    "isNetDeduction": row["is_net_deduction"],
    "oneOffTaxPercent": row.get("one_off_tax_percent"),
    "benefitType": row.get("benefit_type"),
    # Stored, not derived: the operator's word (api.salary.variable_vacation_pay).
    **({"settlesVariableVacationPay": True} if row.get("settles_variable_vacation_pay") is True else {}),
  }


def _by_employee(rows: Iterable[dict[str, Any]]) -> dict[str, list[dict[str, Any]]]:
  grouped: dict[str, list[dict[str, Any]]] = {}
  for row in rows:
    grouped.setdefault(row["employee_id"], []).append(row)
  return grouped


def _name(emp: Mapping[str, Any]) -> str:
  return f"{js_str(emp.get('first_name'))} {js_str(emp.get('last_name'))}"


def _insert_steps(steps: list[dict[str, Any]], added: Sequence[dict[str, Any]]) -> None:
  """The breakdown names where derived pay came from, next to the additions it is part of."""
  gross = next((i for i, step in enumerate(steps) if step["label"] == "Bruttolön"), len(steps))
  steps[gross:gross] = added


async def _rows(session: AsyncSession, sql: str, params: dict[str, Any]) -> list[dict[str, Any]]:
  result = await attempt(session, sql, params)
  if result.error is not None:
    raise _Refused(_db_error(result.error))
  return json_rows(result)


@dataclass
class _RunContext:
  """The run and the company's conventions, the same for every employee."""

  company_id: Any
  run: dict[str, Any]
  payment_date: str
  payment_year: int
  config: dict[str, Any]
  policy: dict[str, str]
  round_net_to_whole_krona: bool
  vacation_year_basis: str
  tax_rates: list[dict[str, Any]]
  # The pay month prorates the fixed salary; the deviation window is where absence and worked days are read from.
  period_start: str
  period_end: str
  deviation_start: str
  deviation_end: str
  log: Any

  @property
  def vacation_year_start(self) -> str:
    return get_vacation_year_start(self.payment_date, self.vacation_year_basis)


@dataclass
class _RunInputs:
  """Everything the per-employee pricing reads, by employee id."""

  premium_rules: list[dict[str, Any]]
  opening: dict[str, tuple[str, float]]
  ytd: dict[str, dict[str, Any]]
  absence: dict[str, EmployeeAbsenceRows]
  worked_days: dict[str, list[dict[str, Any]]]
  benefits: dict[str, list[dict[str, Any]]]
  recurring: dict[str, list[dict[str, Any]]]
  variable_pay_runs: dict[str, list[VariablePayRun]]
  procentregeln_basis: dict[str, list[ProcentregelnBasisPayslip]]


@dataclass
class _Totals:
  gross: float = 0
  tax: float = 0
  net: float = 0
  avgifter: float = 0
  vacation_accrual: float = 0
  employer_cost: float = 0


@dataclass
class _Outcome:
  """What pricing the roster decides to write and to say. Nothing is written until every employee is priced."""

  totals: _Totals = field(default_factory=_Totals)

  stale_salary_type_rows: list[dict[str, Any]] = field(default_factory=list)
  hourly_line_refresh_ids: list[str] = field(default_factory=list)
  monthly_line_amounts: list[tuple[str, float]] = field(default_factory=list)
  line_flag_fixes: list[tuple[str, dict[str, bool]]] = field(default_factory=list)
  derived_line_rows: list[dict[str, Any]] = field(default_factory=list)
  roster_writes: list[tuple[str, dict[str, Any]]] = field(default_factory=list)

  # Employee names (some with a figure) per warning.
  unreadable_personnummer: list[str] = field(default_factory=list)
  lakarintyg: list[str] = field(default_factory=list)
  fk_reporting: list[str] = field(default_factory=list)
  late_days: list[str] = field(default_factory=list)
  hand_lines_beside_late_days: list[str] = field(default_factory=list)
  hourly_karens: list[str] = field(default_factory=list)
  double_benefit_adjustments: list[str] = field(default_factory=list)
  vaxa_stod_refunds: list[str] = field(default_factory=list)
  variable_vacation_pay: list[str] = field(default_factory=list)
  net_repayments: list[str] = field(default_factory=list)
  vacation_days_pay: list[str] = field(default_factory=list)

  # Collected for the whole roster, then refused together: vacation days nothing can price, and semesterlön for
  # rörliga lönedelar paid with the salary that cannot be accepted.
  vacation_pay_issues: list[dict[str, str]] = field(default_factory=list)
  paid_with_salary_issues: list[dict[str, str]] = field(default_factory=list)


def _named_refusal(code: str, reason: str, issues: list[dict[str, str]]) -> RunSalaryCalculationResult:
  return RunSalaryCalculationResult(
    ok=False,
    code=code,
    details={"reason": reason, "issues": issues},
    message_sv=" ".join(f"{issue['employee']}: {issue['message']}" for issue in issues),
    message_en=" ".join(f"{issue['employee']}: {issue['message_en']}" for issue in issues),
  )


async def run_salary_calculation(session: AsyncSession, *, company_id: Any, salary_run_id: str, log: Any, request_id: str | None) -> RunSalaryCalculationResult:
  """The per-employee calculation of a draft run: the updated salary_runs row and the warnings, or the structured
  failure (SALARY_RUN_NOT_FOUND, SALARY_RUN_CALCULATE_FAILED, SALARY_PAYROLL_CONFIG_MISSING, VALIDATION_ERROR,
  SALARY_RUN_TAX_TABLE_MISSING (503), SALARY_RUN_VACATION_PAY_UNDETERMINED,
  SALARY_RUN_VARIABLE_VACATION_PAY_WITH_SALARY_INVALID or DATABASE_ERROR)."""
  try:
    return await _calculate(session, company_id=company_id, run_id=salary_run_id, log=log, request_id=request_id)
  except _Refused as refused:
    return refused.result


async def _calculate(session: AsyncSession, *, company_id: Any, run_id: str, log: Any, request_id: str | None) -> RunSalaryCalculationResult:
  op_log = log.bind(salaryRunId=run_id)

  # 1. The run exists, belongs to the company and is a draft.
  run_result = await attempt(
    session, "SELECT * FROM salary_runs WHERE id = CAST(CAST(:id AS text) AS uuid) AND company_id = :c", {"id": run_id, "c": company_id}
  )
  if run_result.error is not None or len(run_result.rows) != 1:
    return _fail("SALARY_RUN_NOT_FOUND")
  run = json_row(run_result.rows[0])
  if run["status"] != "draft":
    return _fail("SALARY_RUN_CALCULATE_FAILED", {"currentStatus": run["status"], "reason": "not_draft"})

  payment_date: str = run["payment_date"]
  payment_year = int(payment_date.split("-")[0])

  # 2. The year's config: a year without rates is a known state reported by name; any other failure propagates.
  try:
    config = await load_payroll_config(session, payment_year)
  except PayrollConfigMissingError as err:
    return _fail(err.code, {"paymentYear": payment_year})

  # 2b. Öresavrundning and the calculation conventions. A missing row or {} is every default; a stored policy that
  # does not parse (only reachable by direct SQL) refuses the run rather than calculating on defaults.
  settings_result = await attempt(
    session,
    "SELECT salary_net_rounding, salary_calculation_policy, salary_vacation_year_basis, salary_regional_support, "
    + "salary_vacation_liability_method FROM company_settings WHERE company_id = :c",
    {"c": company_id},
  )
  if settings_result.error is not None:
    return _db_error(settings_result.error)
  if len(settings_result.rows) > 1:
    return _fail("DATABASE_ERROR", {"message": "JSON object requested, multiple (or no) rows returned"})
  company_settings = json_row(settings_result.rows[0]) if settings_result.rows else {}
  # Read the way get_vacation_year_basis does: anything but statutory is calendar.
  vacation_year_basis = "statutory_apr_mar" if company_settings.get("salary_vacation_year_basis") == "statutory_apr_mar" else "calendar"
  stored_policy = company_settings.get("salary_calculation_policy")
  policy_parse = safe_parse(SalaryCalculationPolicySchema, {} if stored_policy is None else stored_policy)
  if not policy_parse.success or policy_parse.error is not None:
    issues = policy_parse.error.issues if policy_parse.error is not None else []
    return _fail(
      "VALIDATION_ERROR",
      {"reason": "salary_calculation_policy_invalid", "issues": [f"{'.'.join(js_str(p) for p in issue.path)}: {issue.message}" for issue in issues]},
    )
  calculation_policy: dict[str, str] = zod_output(policy_parse.data)

  # 3. The roster: salary_run_employees with the employee and the line items (company-filtered explicitly).
  roster_result = await attempt(
    session,
    """
      SELECT to_jsonb(sre) || jsonb_build_object(
        'employee', (SELECT to_jsonb(e) FROM employees e WHERE e.id = sre.employee_id),
        'line_items', coalesce((SELECT jsonb_agg(to_jsonb(li) ORDER BY li.ctid) FROM salary_line_items li
                                WHERE li.salary_run_employee_id = sre.id), '[]'::jsonb)
      ) AS row
      FROM salary_run_employees sre
      WHERE sre.salary_run_id = CAST(CAST(:id AS text) AS uuid) AND sre.company_id = :c
      ORDER BY sre.created_at, sre.ctid
    """,
    {"id": run_id, "c": company_id},
  )
  if roster_result.error is not None:
    return _db_error(roster_result.error)
  # An empty roster is valid: a nolldeklaration still needs the frozen snapshot and zero totals.
  run_employees: list[dict[str, Any]] = [r["row"] for r in json_rows(roster_result)]

  # 4. Every employee has what the engine needs; all problems are collected.
  validation_errors: list[str] = []
  for sre in run_employees:
    emp = sre.get("employee")
    if not emp:
      continue
    name = _name(emp)
    monthly = sre.get("monthly_salary")
    if emp["salary_type"] == "monthly" and monthly is not None and monthly < 0:
      validation_errors.append(f"{name}: Månadslön kan inte vara negativ")
    if emp["salary_type"] == "hourly" and (not emp.get("hourly_rate") or emp["hourly_rate"] <= 0):
      validation_errors.append(f"{name}: Timlön saknas eller är 0")
    if emp.get("f_skatt_status") == "a_skatt" and not emp.get("is_sidoinkomst") and not emp.get("tax_table_number"):
      validation_errors.append(f"{name}: Skattetabell saknas (krävs för A-skatt)")
    workdays = emp.get("workdays_per_week")
    if calculation_policy["long_leave"] == "calendar_after_five_workdays" and (5 if workdays is None else workdays) != 5:
      validation_errors.append(f"{name}: Kalenderdagsavdrag kräver femdagarsvecka (arbetsdagar per vecka måste vara 5)")
    for li in sre.get("line_items") or []:
      one_off_error = validate_one_off_tax_line(
        {
          "one_off_tax_percent": li.get("one_off_tax_percent"),
          "item_type": li.get("item_type"),
          "amount": li.get("amount"),
          "is_taxable": li.get("is_taxable"),
          "is_gross_deduction": li.get("is_gross_deduction"),
          "is_net_deduction": li.get("is_net_deduction"),
        }
      )
      if one_off_error:
        validation_errors.append(f"{name}: {js_str(li.get('description'))}: {one_off_error}")
  if validation_errors:
    return _fail("VALIDATION_ERROR", {"issues": validation_errors, "reason": "employee_data_incomplete"})

  # 5. Every needed tax table in one batch; when neither Skatteverket nor the fallback serves it, a retryable 503.
  table_numbers = list(dict.fromkeys(e["employee"]["tax_table_number"] for e in run_employees if e.get("employee") and e["employee"].get("tax_table_number")))
  columns = list(dict.fromkeys(e["employee"]["tax_column"] for e in run_employees if e.get("employee") and e["employee"].get("tax_column")))
  tax_rates: list[dict[str, Any]] = []
  tax_table_source = "api"
  if table_numbers:
    try:
      fetched = await fetch_all_tax_table_rates_for_run(payment_year, table_numbers, columns or [1])
      tax_rates = fetched["rates"]
      tax_table_source = fetched["source"]
    except TaxTableUnavailableError as err:
      return _fail("SALARY_RUN_TAX_TABLE_MISSING", {"reason": err.message, "paymentYear": payment_year, "tableNumbers": table_numbers}, 503)

  # 6. Cutover opening balances and the YTD carried into this period (display and reporting only). A failed read
  # fails the calculation rather than silently dropping prior months.
  roster_employee_ids = [str(sre["employee_id"]) for sre in run_employees]
  opening_by_employee: dict[str, tuple[str, float]] = {}
  try:
    opening_rows = await load_opening_balances(session, company_id, roster_employee_ids)
    for opening in opening_rows:
      adjustment = opening.get("karens_periods_adjustment")
      opening_by_employee[opening["employee_id"]] = (str(opening["cutover_date"]), 0 if adjustment is None else adjustment)
    ytd_by_employee = await compute_prior_ytd(
      session,
      company_id=company_id,
      period_year=run["period_year"],
      period_month=run["period_month"],
      employee_ids=roster_employee_ids,
      opening_rows=opening_rows,
    )
  except Exception as err:
    return _fail("DATABASE_ERROR", {"reason": str(err) or "YTD aggregation failed"})

  # 7. The two windows and what the pricing reads, once for the roster.
  pay_month = month_window(run["period_year"], run["period_month"])
  deviation = run_deviation_window(run)
  ctx = _RunContext(
    company_id=company_id,
    run=run,
    payment_date=payment_date,
    payment_year=payment_year,
    config=config,
    policy=calculation_policy,
    round_net_to_whole_krona=company_settings.get("salary_net_rounding") is True,
    vacation_year_basis=vacation_year_basis,
    tax_rates=tax_rates,
    period_start=pay_month.start,
    period_end=pay_month.end,
    deviation_start=deviation.start,
    deviation_end=deviation.end,
    log=op_log,
  )
  roster = [sre for sre in run_employees if sre.get("employee")]
  inputs = await _load_inputs(session, ctx, roster, opening=opening_by_employee, ytd=ytd_by_employee)

  # 8. Per employee: in memory, no reads and no writes. An employee whose vacation cannot be priced is collected.
  outcome = _Outcome()
  for sre in roster:
    _price_employee(ctx, inputs, sre, outcome)
  if outcome.vacation_pay_issues:
    return _named_refusal("SALARY_RUN_VACATION_PAY_UNDETERMINED", "vacation_pay_undetermined", outcome.vacation_pay_issues)
  if outcome.paid_with_salary_issues:
    return _named_refusal("SALARY_RUN_VARIABLE_VACATION_PAY_WITH_SALARY_INVALID", "variable_vacation_pay_with_salary_invalid", outcome.paid_with_salary_issues)

  # 9. The derived rows and the roster rows.
  await _write_outcome(session, ctx, [str(sre["id"]) for sre in roster], outcome)

  # 10. Run totals and the frozen calculation_params, with the conventions the run was calculated with.
  totals = outcome.totals
  updated_run = await update_returning(
    session,
    "salary_runs",
    {
      "total_gross": _r(totals.gross),
      "total_tax": _r(totals.tax),
      "total_net": _r(totals.net),
      "total_avgifter": _r(totals.avgifter),
      "total_vacation_accrual": _r(totals.vacation_accrual),
      "total_employer_cost": _r(totals.employer_cost),
      "calculation_params": {
        **serialize_payroll_config(config),
        "salary_calculation_policy": calculation_policy,
        # The attested regionalt stöd and how the vacation verifikat books the liability: each only when on, so a run
        # calculated without it keeps its snapshot shape.
        **({REGIONAL_SUPPORT_PARAM: True} if company_settings.get("salary_regional_support") is True else {}),
        **(
          {VACATION_LIABILITY_METHOD_PARAM: "remeasure"}
          if vacation_liability_method_from(company_settings.get("salary_vacation_liability_method")) == "remeasure"
          else {}
        ),
      },
    },
    {"id": run_id, "company_id": company_id},
  )
  if updated_run.error is not None:
    return _db_error(updated_run.error)
  if len(updated_run.rows) != 1:
    return _fail("DATABASE_ERROR", {"message": "JSON object requested, multiple (or no) rows returned"})

  warnings = _warnings(ctx, outcome, tax_table_source)
  op_log.info("salary calculation complete", requestId=request_id, salaryRunId=run_id, warningCount=len(warnings), taxTableSource=tax_table_source)
  return RunSalaryCalculationResult(ok=True, run=json_row(updated_run.rows[0]), warnings=warnings)


async def _load_inputs(
  session: AsyncSession, ctx: _RunContext, roster: list[dict[str, Any]], *, opening: dict[str, tuple[str, float]], ytd: dict[str, dict[str, Any]]
) -> _RunInputs:
  company = {"c": ctx.company_id}
  window = {"s": ctx.deviation_start, "t": ctx.deviation_end}
  on_roster = "employee_id = ANY(CAST(CAST(:e AS text[]) AS uuid[]))"

  # Validity is judged per worked minute by the engine (a rule that ended mid-period still pays the days before).
  premium_rules = await _rows(session, "SELECT * FROM shift_premium_rules WHERE company_id = :c AND is_active = true ORDER BY ctid", company)

  # The run's late days: register days from an earlier, already paid or declared period carried to this run, or to a
  # run it corrects. A day carried elsewhere is never one of this window's days.
  try:
    reader_run_ids = await late_day_reader_run_ids(session, ctx.company_id, ctx.run)
  except RuntimeError as err:
    raise _Refused(_fail("DATABASE_ERROR", {"reason": str(err)})) from err

  employees = {str(sre["employee"]["id"]): sre["employee"] for sre in roster}
  employee_ids = list(employees)
  absence = await load_run_absence(
    session,
    company_id=ctx.company_id,
    employee_ids=employee_ids,
    period_start=ctx.deviation_start,
    period_end=ctx.deviation_end,
    with_context=ctx.policy["long_leave"] == "calendar_after_five_workdays",
    # The VAB and parental 120-date cap counts within the intjänandeår (SemL 17 a §).
    earning_year_start=get_vacation_year_start(ctx.deviation_start, ctx.vacation_year_basis),
    reader_run_ids=reader_run_ids,
  )

  # Worked days of the hourly employees (everyone's when premium rules exist), and every employee's late hours: hours
  # carried here for an employee no longer on the run have no other reader.
  priced_by_day = [e for e, emp in employees.items() if emp["salary_type"] == "hourly" or premium_rules]
  worked_columns = "SELECT employee_id, hours, work_date, start_time, end_time, carried_to_run_id FROM salary_worked_days WHERE company_id = :c"
  in_window = "work_date BETWEEN CAST(:s AS text)::date AND CAST(:t AS text)::date"
  window_rows = await _rows(
    session, f"{worked_columns} AND {on_roster} AND {in_window} ORDER BY employee_id, work_date", {**company, **window, "e": priced_by_day}
  )
  late_rows = await _rows(
    session,
    f"{worked_columns} AND carried_to_run_id = ANY(CAST(CAST(:runs AS text[]) AS uuid[])) AND NOT ({in_window}) ORDER BY employee_id, work_date",
    {**company, **window, "runs": reader_run_ids},
  )
  worked = [*(row for row in window_rows if register_row_read_by_run(row, reader_run_ids, True)), *late_rows]
  worked_days = _by_employee(worked)

  # In registration order, the order the rows' sort_order follows.
  valid_from = f"{on_roster} AND company_id = :c AND is_active = true AND valid_from <= CAST(:p AS text)::date"
  still_valid = "(valid_to IS NULL OR valid_to >= CAST(:p AS text)::date) ORDER BY created_at, id"
  registers = {**company, "e": employee_ids, "p": ctx.payment_date}
  benefits = await _rows(
    session, f"SELECT id, employee_id, benefit_type, description, monthly_value FROM employee_benefits WHERE {valid_from} AND {still_valid}", registers
  )
  recurring = await _rows(session, f"SELECT * FROM employee_recurring_lines WHERE {valid_from} AND {still_valid}", registers)

  # Other payslips the vacation pay is derived from: under sammalöneregeln from the start of the previous semesterår to
  # the end of the current one, under procentregeln (only with paid vacation days to price) the year before.
  year_start = ctx.vacation_year_start
  sammalone_ids = [e for e, emp in employees.items() if emp.get("vacation_rule") == "sammaloneregeln"]
  procentregeln_ids = [
    str(sre["employee"]["id"])
    for sre in roster
    if sre["employee"].get("vacation_rule") == "procentregeln" and paid_like_days_off(vacation_days_off(sre.get("line_items") or [])) > 0
  ]
  history = {"company_id": ctx.company_id, "from_": previous_vacation_year_start(year_start), "exclude_run_id": str(ctx.run["id"])}
  try:
    variable_pay_runs = await load_variable_pay_runs(session, employee_ids=sammalone_ids, to=get_vacation_year_bounds(year_start)["end"], **history)
    procentregeln_basis = await load_procentregeln_basis_payslips(session, employee_ids=procentregeln_ids, to=year_start, **history)
  except DBAPIError as err:
    raise _Refused(_db_error(err)) from err

  await _refuse_stranded_late_days(session, ctx, employees, absence, worked_days)
  return _RunInputs(
    premium_rules=premium_rules,
    opening=opening,
    ytd=ytd,
    absence=absence,
    # Only the hourly and premium employees price worked days.
    worked_days={e: worked_days[e] for e in priced_by_day if e in worked_days},
    benefits=_by_employee(benefits),
    recurring=_by_employee(recurring),
    variable_pay_runs=variable_pay_runs,
    procentregeln_basis=procentregeln_basis,
  )


async def _refuse_stranded_late_days(
  session: AsyncSession,
  ctx: _RunContext,
  employees: Mapping[str, Any],
  absence: Mapping[str, EmployeeAbsenceRows],
  worked_days: Mapping[str, list[dict[str, Any]]],
) -> None:
  """Late days carried to this run for an employee no longer on it: no other run reads them, so the run is refused by
  name until the employee is back or the days are gone."""
  stranded: dict[str, list[str]] = {}
  for employee_id, rows in absence.items():
    if employee_id not in employees and rows.late_days:
      stranded[employee_id] = [d["absence_date"] for d in rows.late_days]
  for employee_id, days in worked_days.items():
    late = [d["work_date"] for d in days if d["carried_to_run_id"]]
    if employee_id not in employees and late:
      stranded[employee_id] = [*stranded.get(employee_id, []), *late]
  if not stranded:
    return
  found = await attempt(
    session,
    "SELECT id, first_name, last_name FROM employees WHERE company_id = :c AND id = ANY(CAST(CAST(:e AS text[]) AS uuid[]))",
    {"c": ctx.company_id, "e": list(stranded)},
  )
  names = {str(e["id"]): f"{e['first_name'] or ''} {e['last_name'] or ''}".strip() for e in found.rows}
  raise _Refused(
    _fail(
      "VALIDATION_ERROR",
      {
        "reason": "late_days_without_payslip",
        "issues": [
          f"{names.get(employee_id) or employee_id}: dagar från en tidigare period ({describe_late_dates(dates)}) är knutna till lönekörningen, "
          + "men den anställde finns inte på den. Lägg till den anställde igen, eller ta bort dagarna."
          for employee_id, dates in stranded.items()
        ],
      },
    )
  )


def _derive_absence(ctx: _RunContext, inputs: _RunInputs, emp: Mapping[str, Any], run_monthly_salary: Any) -> dict[str, Any]:
  """The employee's absence lines from the per-day records. The cutover karens adjustment applies only while the
  12-month högriskskydd lookback still reaches pre-cutover time."""
  emp_id = str(emp["id"])
  cutover_date, adjustment = inputs.opening.get(emp_id, ("", 0))
  lookback_start = (date.fromisoformat(ctx.deviation_start) - timedelta(days=365)).isoformat()
  hours_per_week, workdays_per_week = emp.get("hours_per_week"), emp.get("workdays_per_week")
  hourly_pay = emp["salary_type"] == "hourly"
  try:
    return derive_employee_absence(
      inputs.absence.get(emp_id),
      # The pay the deductions come off: a 10 % employee's karensavdrag is taken from 10 % of the salary. Hourly pay
      # has no such salary (a stale one must never be deducted from timlön): its sick pay is priced from the timlön.
      monthly_salary=0 if hourly_pay else degree_adjusted_monthly_salary(run_monthly_salary, emp.get("employment_degree")),
      salary_type="hourly" if hourly_pay else "monthly",
      hourly_rate=emp.get("hourly_rate") if hourly_pay else None,
      payroll_config=ctx.config,
      period_start=ctx.deviation_start,
      period_end=ctx.deviation_end,
      karens_periods_adjustment=adjustment if adjustment > 0 and lookback_start < cutover_date[:10] else 0,
      daily_divisor=daily_divisor(workdays_per_week),
      hours_per_day=scheduled_hours_per_day(hours_per_week, workdays_per_week),
      hours_per_week=_weekly_hours(emp),
      workdays_per_week=workdays_per_week if workdays_per_week is not None and workdays_per_week > 0 else 5,
      calculation_policy=ctx.policy,
    )
  except AbsenceInputError as err:
    # An input the sick pay cannot be priced without: refuse by name rather than pay 0 kr.
    raise _Refused(_fail("VALIDATION_ERROR", {"issues": [f"{_name(emp)}: {err}"], "reason": "absence_input_incomplete"})) from err


def _weekly_hours(emp: Mapping[str, Any]) -> float:
  hours = emp.get("hours_per_week")
  return hours if hours is not None and hours > 0 else 40


def _sum_hours(days: Iterable[Mapping[str, Any]]) -> float:
  total = 0.0
  for day in days:
    total = round_ore_double(total + _num(day["hours"]))
  return total


def _price_employee(ctx: _RunContext, inputs: _RunInputs, sre: dict[str, Any], out: _Outcome) -> None:
  emp = sre["employee"]
  sre_id, emp_id = str(sre["id"]), str(emp["id"])
  name = _name(emp)
  hourly_pay = emp["salary_type"] == "hourly"
  stored_lines: list[dict[str, Any]] = sre.get("line_items") or []

  def derived_row(item_type: str, description: str, amount: float, sort_order: int, **values: Any) -> dict[str, Any]:
    """A row the calculation owns. account_number None: the booking resolves the type's default account."""
    return {
      "salary_run_employee_id": sre_id,
      "company_id": str(ctx.company_id),
      "item_type": item_type,
      "description": description,
      "quantity": 1,
      "amount": amount,
      **payslip_line_flags(item_type),
      "account_number": None,
      "sort_order": sort_order,
      **values,
    }

  # 8-. A row whose pay type snapshot predates a switch between hourly and monthly pay gets the snapshot and its
  # Grundlön/Timlön line brought in line first (step 9a). It never had a monthly salary of its own, so it is priced
  # from the employee's, the figure 9a writes back (crm#1337).
  stale_salary_type = bool(sre.get("salary_type") and emp.get("salary_type") and sre["salary_type"] != emp["salary_type"])
  if stale_salary_type:
    out.stale_salary_type_rows.append(sre)
  run_monthly_salary = run_monthly_salary_for(emp) if stale_salary_type else sre.get("monthly_salary")
  # The månadslön at the employment degree, never prorated for a partial month; hourly pay has none.
  degree_salary = 0 if hourly_pay else degree_adjusted_monthly_salary(run_monthly_salary, emp.get("employment_degree"))

  # 8a. Absence.
  absence = _derive_absence(ctx, inputs, emp, run_monthly_salary)
  absence_rows = inputs.absence.get(emp_id) or EmployeeAbsenceRows()

  # 8b. Worked hours. Late hours are paid on top of the period's own: they never replace the total set on the run row,
  # and the hours_worked snapshot leaves them out.
  worked_days = inputs.worked_days.get(emp_id, [])
  own_days = [d for d in worked_days if not d["carried_to_run_id"]]
  late_worked = [d["work_date"] for d in worked_days if d["carried_to_run_id"]]
  hours_worked = sre.get("hours_worked")
  priced_hours = hours_worked
  hourly_line_rows: list[dict[str, Any]] = []
  if hourly_pay:
    calendar_hours = _sum_hours(own_days)
    late_hours = _sum_hours(d for d in worked_days if d["carried_to_run_id"])
    ctx.log.info(
      "Derived hours_worked from calendar",
      employeeId=emp_id,
      periodStart=ctx.deviation_start,
      periodEnd=ctx.deviation_end,
      rowCount=len(own_days),
      derivedHoursWorked=calendar_hours,
      lateRowCount=len(late_worked),
      lateHours=late_hours,
    )
    total_on_row = _num(hours_worked)
    priced_hours = round_ore_double((calendar_hours if calendar_hours > 0 else total_on_row) + late_hours)
    if calendar_hours > 0:
      hours_worked = calendar_hours
    # One Timlön line with the hours step 8f prices; its rate and an account chosen on it stay on it.
    hourly_rate = _num(emp.get("hourly_rate"))
    if priced_hours > 0 and hourly_rate > 0:
      current = next((li for li in stored_lines if li["item_type"] == "hourly_salary"), {})
      out.hourly_line_refresh_ids.append(sre_id)
      hourly_line_rows.append(
        derived_row(
          "hourly_salary",
          "Timlön" + late_days_suffix(late_worked, not own_days and not total_on_row > 0),
          _r(hourly_rate * priced_hours),
          0,
          quantity=priced_hours,
          unit_price=emp.get("hourly_rate"),
          account_number=current.get("account_number"),
        )
      )
  else:
    # The displayed Grundlön row is the engine's own Step 1, written only when it differs.
    base_amount = monthly_base_salary(
      {
        "monthlySalary": run_monthly_salary or 0,
        "employmentDegree": emp.get("employment_degree"),
        "employmentStart": emp.get("employment_start"),
        "employmentEnd": emp.get("employment_end"),
        "periodStart": ctx.period_start,
        "periodEnd": ctx.period_end,
        "calculationPolicy": ctx.policy,
      }
    )
    if stale_salary_type or any(li["item_type"] == "monthly_salary" and li["amount"] != base_amount for li in stored_lines):
      out.monthly_line_amounts.append((sre_id, base_amount))

  if absence_rows.late_days or late_worked:
    out.late_days.append(name)
  if ctx.run.get("corrects_run_id") and absence_rows.late_days:
    out.hand_lines_beside_late_days += [f'{name} ("{li.get("description") or ""}")' for li in stored_lines if is_hand_deduction_line(li)]
  if absence["flagLakarintyg"]:
    out.lakarintyg.append(name)
  if absence["flagFkReporting"]:
    out.fk_reporting.append(name)
  # An hourly karensavdrag rests on the weekly hours registered on the employee (SjLL 6 § 2 st), so they are named.
  if hourly_pay and any(li["item_type"] == "sick_karens" for li in absence["lineItems"]):
    out.hourly_karens.append(f"{name} ({js_number(_weekly_hours(emp))} tim/vecka)")

  # 8c. Absence rows. A line whose days include late days names their dates.
  def late_suffix(item_type: str) -> str:
    absence_type = _ABSENCE_TYPE_OF_LINE.get(item_type)
    late = [d["absence_date"] for d in absence_rows.late_days if d["absence_type"] == absence_type]
    return late_days_suffix(late, len(late) == sum(1 for d in absence_rows.period_days if d["absence_type"] == absence_type))

  absence_line_rows = [
    derived_row(
      li["item_type"],
      li["description"] + late_suffix(li["item_type"]),
      _r(li["amount"]),
      100 + idx,
      quantity=li["quantity"],
      is_vacation_basis=li["is_vacation_basis"],
    )
    for idx, li in enumerate(absence["lineItems"])
  ]

  # 8d. Benefit rows from employee_benefits valid on the payment date.
  valued = [b for b in inputs.benefits.get(emp_id, []) if _num(b["monthly_value"]) > 0]
  benefit_rows = [
    derived_row(
      BENEFIT_TYPE_TO_LINE_ITEM.get(b["benefit_type"], "benefit_other"), b["description"], _r(_num(b["monthly_value"])), 200 + idx, source_benefit_id=b["id"]
    )
    for idx, b in enumerate(valued)
  ]

  # 8d2. Shift-premium rows (OB-tillägg, övertid). Every row carries the rule as used, so the line can be explained
  # after the rule changes.
  premium_rows: list[dict[str, Any]] = []
  if inputs.premium_rules and worked_days:
    pay = premium_pay_basis(
      {
        "salary_type": emp["salary_type"],
        "hourly_rate": emp.get("hourly_rate"),
        "monthly_salary": run_monthly_salary,
        "employment_degree": emp.get("employment_degree"),
        "hours_per_week": emp.get("hours_per_week"),
      }
    )
    premium_lines = compute_premium_lines(
      employee_id=emp_id,
      base_hourly_rate=pay.hourly_rate,
      monthly_salary=pay.monthly_salary,
      worked_days=[{**d, "hours": _num(d["hours"])} for d in worked_days],
      rules=inputs.premium_rules,
    )
    premium_rows = [
      derived_row(
        line["itemType"],
        line["description"],
        line["amount"],
        300 + idx,
        quantity=line["hours"],
        source_premium_rule_id=line["sourceRuleId"],
        premium_basis=line["basis"],
      )
      for idx, line in enumerate(premium_lines)
    ]

  # 8d3. Recurring rows. A text row is copied as words only and sorts directly under the base salary row; any other row
  # carries its own account override and the benefit a payment row pays for.
  recurring_rows: list[dict[str, Any]] = []
  text_count = 0
  for idx, r in enumerate(inputs.recurring.get(emp_id, [])):
    if is_text_row(r):
      row = derived_row("text", r["description"], 0, RECURRING_TEXT_SORT_ORDER + text_count, quantity=None)
      text_count += 1
    else:
      row = derived_row(
        r["item_type"],
        r["description"],
        round_ore_double(_num(r["amount"])),
        250 + idx,
        account_number=r.get("account_number") or None,
        benefit_type=r.get("benefit_type"),
      )
    recurring_rows.append({**row, "source_recurring_line_id": r["id"]})

  # 8e. The line items fed to the engine: the manual rows plus the fresh derivations. A base salary line of the row's
  # pay type, or of the one it had before a switch, is display only; a text row is words only.
  pay_types = [emp["salary_type"], sre.get("salary_type")]
  line_items: list[dict[str, Any]] = []
  for li in stored_lines:
    if is_calculated_line(li) or is_text_row(li) or is_base_salary_display_line(li["item_type"], pay_types):
      continue
    # The type's flags, not the stored ones: a row written before the line commands derived them keeps its type's
    # meaning, and is stored right again (step 9b) for the booking and the reports that read the row.
    flags = payslip_line_flags(li["item_type"])
    if any(li.get(flag) is not value for flag, value in flags.items()):
      out.line_flag_fixes.append((li["id"], flags))
    line_items.append(_engine_line({**li, **flags}))
  line_items += [_engine_line(row) for row in (*absence["lineItems"], *benefit_rows, *premium_rows, *recurring_rows) if not is_text_row(row)]

  # 8e0. Pay for the vacation days taken: every vacation line without an amount is priced from the employee's rule. The
  # days stay on the operator's own line, which the vacation ledger counts, so the derived rows have no quantity.
  days = vacation_days_off(stored_lines)
  vacation_pay_rows: list[dict[str, Any]] = []
  extra_steps: list[dict[str, Any]] = []
  vacation_days_per_year = emp.get("vacation_days_per_year")
  if paid_like_days_off(days) > 0 or days.unpaid > 0 or days.advance > 0:
    vacation_pay = derive_vacation_days_pay(
      vacation_rule=emp["vacation_rule"],
      salary_type="hourly" if hourly_pay else "monthly",
      monthly_salary=degree_salary,
      semestertillagg_rate=emp.get("semestertillagg_rate"),
      daily_divisor=daily_divisor(emp.get("workdays_per_week")),
      paid_days_per_day_off=paid_days_per_day_off(vacation_days_per_year, emp.get("workdays_per_week")),
      days=days,
      procentregeln_value=procentregeln_day_value(
        payment_date=ctx.payment_date,
        basis=ctx.vacation_year_basis,
        employment_start=emp["employment_start"],
        employment_end=emp.get("employment_end"),
        vacation_days_per_year=vacation_days_per_year,
        vacation_pay_rate=emp.get("vacation_pay_rate"),
        payslips=inputs.procentregeln_basis.get(emp_id, []),
      )
      if emp["vacation_rule"] == "procentregeln" and paid_like_days_off(days) > 0
      else None,
    )
    if isinstance(vacation_pay, VacationPayReason):
      out.vacation_pay_issues.append({"employee": name, "message": vacation_pay.sv, "message_en": vacation_pay.en})
      return
    extra_steps += vacation_pay.steps
    vacation_pay_rows = [
      derived_row(
        "vacation",
        pay_row.description,
        pay_row.amount,
        pay_row.sort_order,
        quantity=None,
        # Whether the row replaces salary is the one thing its type cannot say.
        is_vacation_basis=pay_row.is_deduction,
        is_gross_deduction=pay_row.is_deduction,
        calculation_source=VACATION_PAY_SOURCE,
      )
      for pay_row in vacation_pay.rows
    ]
    line_items += [_engine_line(row) for row in vacation_pay_rows]
    if vacation_pay_rows:
      out.vacation_days_pay.append(name)

  # 8e0b. Semesterlön for rörliga lönedelar paid with the salary under a kollektivavtal: only what this payslip's own
  # variable pay earns.
  vacation_rate = resolve_vacation_pay_rate(vacation_days_per_year, emp.get("vacation_pay_rate"))
  issue = paid_with_salary_issue(vacation_rule=emp["vacation_rule"], lines=line_items, variable_pay=sammalone_variable_pay(line_items), rate=vacation_rate)
  if issue is not None:
    out.paid_with_salary_issues.append({"employee": name, **paid_with_salary_issue_message(issue)})
    return

  # 8e1. Semesterlön for rörliga lönedelar that fell due during the semesterår (SemL 16 a § tredje stycket, 26 §, 29 §):
  # paid in the first run after the year ends, or with the final pay.
  variable_pay_rows: list[dict[str, Any]] = []
  if emp["vacation_rule"] == "sammaloneregeln":
    row_and_step = _variable_vacation_pay(ctx, inputs.variable_pay_runs.get(emp_id, []), emp, line_items, vacation_rate)
    if row_and_step is not None:
      (description, amount), step = row_and_step
      variable_pay_rows.append(derived_row("semesterersattning", description, amount, 51, calculation_source=VACATION_COMPENSATION_SOURCE))
      line_items.append(_engine_line(variable_pay_rows[0]))
      extra_steps.insert(0, step)
      out.variable_vacation_pay.append(name)

  # 8e2. An employee's payment for a benefit lowers the taxable förmånsvärde; a payslip that cannot say which benefit it
  # is for is refused by name. A same-amount bruttolöneavdrag only warns.
  resolution = resolve_taxable_benefits([{"item_type": li["itemType"], "amount": li["amount"], "benefit_type": li["benefitType"]} for li in line_items])
  if not resolution.ok or resolution.benefits is None:
    raise _Refused(_fail("VALIDATION_ERROR", benefit_payment_refusal_details(name, resolution.error or "")))
  out.double_benefit_adjustments += describe_double_benefit_adjustments(name, collect_described_lines(stored_lines, recurring_rows), resolution.benefits)

  # 8f. The engine.
  result = calculate_salary(
    {
      "employmentType": emp["employment_type"],
      "salaryType": emp["salary_type"],
      "monthlySalary": run_monthly_salary or 0,
      "hourlyRate": emp.get("hourly_rate") or None,
      "hoursWorked": priced_hours or None,
      "employmentDegree": emp.get("employment_degree"),
      "taxTableNumber": emp.get("tax_table_number"),
      "taxColumn": emp.get("tax_column") or 1,
      "isSidoinkomst": emp.get("is_sidoinkomst"),
      "jamkningPercentage": emp.get("jamkning_percentage"),
      "jamkningValidFrom": emp.get("jamkning_valid_from"),
      "jamkningValidTo": emp.get("jamkning_valid_to"),
      "fSkattStatus": emp.get("f_skatt_status"),
      "extraTaxAmount": emp.get("extra_tax_amount"),
      "extraTaxPercentage": emp.get("extra_tax_percentage"),
      "personnummer": emp.get("personnummer"),
      "paymentDate": ctx.payment_date,
      "vacationRule": emp["vacation_rule"],
      "vacationDaysPerYear": vacation_days_per_year,
      "semestertillaggRate": emp.get("semestertillagg_rate"),
      "vacationPayRate": emp.get("vacation_pay_rate"),
      # Hourly pay's semesterlönegrundande frånvaro (SemL 16 b §).
      "qualifyingAbsenceHours": absence["qualifyingAbsenceHours"] or None,
      "dailyDivisor": daily_divisor(emp.get("workdays_per_week")),
      "vaxaStodEligible": emp.get("vaxa_stod_eligible"),
      "vaxaStodStart": emp.get("vaxa_stod_start"),
      "vaxaStodEnd": emp.get("vaxa_stod_end"),
      "lineItems": line_items,
      "periodStart": ctx.period_start,
      "periodEnd": ctx.period_end,
      "employmentStart": emp.get("employment_start"),
      "employmentEnd": emp.get("employment_end"),
      "roundNetToWholeKrona": ctx.round_net_to_whole_krona,
      "calculationPolicy": ctx.policy,
    },
    ctx.config,
    [dict(r) for r in ctx.tax_rates],
  )
  _insert_steps(result["steps"], extra_steps)
  if result["vaxaStodRefund"]:
    out.vaxa_stod_refunds.append(name)
  if any(li["isNetDeduction"] and li["amount"] > 0 for li in line_items):
    out.net_repayments.append(name)
  if result["personnummerUnreadable"]:
    out.unreadable_personnummer.append(name)

  # The row keeps the engine's raw figures (the calculation trace); snapshots and run totals use the effective ones
  # (review-step overrides applied), as the booking, the payslip and the bank file do.
  effective = effective_row(
    {
      "gross_salary": result["grossSalary"],
      "tax_withheld": result["taxWithheld"],
      "tax_withheld_override": sre.get("tax_withheld_override"),
      "net_salary": result["netSalary"],
      "avgifter_amount": result["avgifterAmount"],
      "avgifter_amount_override": sre.get("avgifter_amount_override"),
      "vacation_accrual": result["vacationAccrual"],
      "vacation_accrual_avgifter": result["vacationAccrualAvgifter"],
      "employee": {"f_skatt_status": emp.get("f_skatt_status")},
    }
  )

  # 8g. The roster row: only computed columns, so the inputs the calculation read keep whatever was stored meanwhile.
  prior = inputs.ytd.get(str(sre["employee_id"])) or {"gross": 0, "tax": 0, "net": 0}
  out.roster_writes.append(
    (
      sre_id,
      {
        "salary_type": emp["salary_type"],
        "hours_worked": hours_worked,
        "gross_salary": result["grossSalary"],
        "gross_deductions": result["grossDeductions"],
        "benefit_values": result["benefitValues"],
        "taxable_income": result["taxableIncome"],
        "tax_withheld": result["taxWithheld"],
        "extra_tax_withheld": result["extraTaxWithheld"],
        "net_deductions": result["netDeductions"],
        "net_salary": result["netSalary"],
        "avgifter_rate": result["avgifterRate"],
        "avgifter_amount": result["avgifterAmount"],
        "avgifter_basis": result["avgifterBasis"],
        "avgifter_category": result["avgifterCategory"],
        "vacation_accrual": result["vacationAccrual"],
        "vacation_accrual_avgifter": result["vacationAccrualAvgifter"],
        "tax_table_number": emp.get("tax_table_number"),
        "tax_column": emp.get("tax_column"),
        "tax_table_year": ctx.payment_year,
        "sick_days": absence["aggregated"]["sickDays"],
        "vab_days": absence["aggregated"]["vabDays"],
        "parental_days": absence["aggregated"]["parentalDays"],
        "vacation_days_taken": sum(_num(li.get("quantity")) for li in stored_lines if li["item_type"] == "vacation" and not is_calculated_line(li)),
        # The lines hold days off, the ledger counts paid days: frozen so a later change to the schedule never
        # re-counts this payslip's leave (SemL 12 a §).
        "vacation_paid_days_per_day_off": paid_days_per_day_off(vacation_days_per_year, emp.get("workdays_per_week")),
        # The proof of a calculation (calculation_state). Without a readable personnummer the avgifter are a
        # placeholder, so the row gets none: review, approval, booking and the AGI refuse it until one can read it.
        "calculation_breakdown": None if result["personnummerUnreadable"] else {"steps": result["steps"]},
        "ytd_gross": round_ore_double((prior["gross"] or 0) + result["grossSalary"]),
        "ytd_tax": round_ore_double((prior["tax"] or 0) + effective.tax_withheld),
        "ytd_net": None if prior["net"] is None else round_ore_double(prior["net"] + effective.net_salary),
      },
    )
  )

  # 8h, 8i. The engine's own semesterersättning row (a hand-entered one survives and was priced above) and the
  # öresavrundning, which is not pay, tax base or avgift basis: the payslip shows it and the booking gets its 3740 row.
  engine_rows: list[dict[str, Any]] = []
  if result["vacationCompensation"] > 0:
    engine_rows.append(
      derived_row("semesterersattning", "Semesterersättning", _r(result["vacationCompensation"]), 50, calculation_source=VACATION_COMPENSATION_SOURCE)
    )
  rounding_rows = [derived_row("oresavrundning", "Öresavrundning", _r(result["netRounding"]), 900)] if result["netRounding"] != 0 else []

  out.derived_line_rows += [
    *hourly_line_rows,
    *benefit_rows,
    *recurring_rows,
    *absence_line_rows,
    *premium_rows,
    *engine_rows,
    *variable_pay_rows,
    *vacation_pay_rows,
    *rounding_rows,
  ]
  out.totals.gross += result["grossSalary"]
  out.totals.tax += effective.tax_withheld
  out.totals.net += effective.net_salary
  out.totals.avgifter += effective.avgifter_amount
  out.totals.vacation_accrual += result["vacationAccrual"]
  out.totals.employer_cost += effective.employer_cost


def _variable_vacation_pay(
  ctx: _RunContext, runs: Sequence[VariablePayRun], emp: Mapping[str, Any], line_items: Sequence[dict[str, Any]], rate: float
) -> tuple[tuple[str, float], dict[str, Any]] | None:
  """The unpaid semesterlön for rörliga lönedelar this payslip pays: its row's (description, amount) and the breakdown
  step, or None when nothing is owed. A final pay settles the running semesterår as well."""
  final_settlement = bool(emp.get("employment_end") and emp["employment_end"] <= ctx.period_end)
  variable = payslip_variable_vacation_pay(
    payment_date=ctx.payment_date,
    basis=ctx.vacation_year_basis,
    rate=rate,
    runs=runs,
    final_settlement=final_settlement,
    this_run_variable_pay=sammalone_variable_pay(line_items),
    this_run_paid_with_salary=variable_vacation_paid_with_salary(line_items),
  )
  owed = variable.owed
  if not owed.unpaid > 0:
    return None
  year_label = vacation_year_label(variable.year_start, ctx.vacation_year_basis)
  if final_settlement:
    year_label += f" och {vacation_year_label(ctx.vacation_year_start, ctx.vacation_year_basis)}"
  description = f"Semesterlön rörliga lönedelar {year_label}"
  return (description, owed.unpaid), {
    "label": f"{description} (Semesterlagen 16 a §)",
    "formula": "rörlig lön sedan föregående semesterårs början (slutlön) × semesterlöneprocent − redan utbetalt"
    if final_settlement
    else "rörlig lön under föregående semesterår × semesterlöneprocent − redan utbetalt",
    "input": {"variable_pay": owed.variable_pay, "rate": owed.rate, "payslips": owed.run_count, "already_paid": owed.already_paid},
    "output": owed.unpaid,
  }


async def _write_outcome(session: AsyncSession, ctx: _RunContext, roster_ids: list[str], out: _Outcome) -> None:
  """Every employee was priced without a refusal, so from here the writes are the whole calculation. One that fails
  stops it with DATABASE_ERROR; the next calculation deletes and rewrites every derived row."""
  company = {"company_id": ctx.company_id}

  # 9a. Stale pay-type snapshots: new Grundlön/Timlön line, old one deleted, snapshot rewritten.
  for sre in out.stale_salary_type_rows:
    emp = sre["employee"]
    hourly = emp["salary_type"] == "hourly"
    error = await refresh_run_employee_salary_type(
      session,
      company_id=ctx.company_id,
      salary_run_employee_id=str(sre["id"]),
      salary_type=emp["salary_type"],
      monthly_salary=run_monthly_salary_for(emp),
      amount=round_ore_double(_num(emp.get("hourly_rate")) * _num(sre.get("hours_worked"))) if hourly else 0,
      quantity=sre.get("hours_worked") if hourly else None,
      unit_price=emp.get("hourly_rate") if hourly else None,
    )
    if error is not None:
      raise _Refused(_db_error(error))

  # 9b. Changed Grundlön amounts: display only, so a failed update does not fail the calculation. The stored flags are
  # not: the booking reads them.
  for sre_id, amount in out.monthly_line_amounts:
    await update_returning(
      session, "salary_line_items", {"amount": amount}, {"salary_run_employee_id": sre_id, **company, "item_type": "monthly_salary"}, returning="id"
    )
  for line_id, flags in out.line_flag_fixes:
    fixed = await update_returning(session, "salary_line_items", flags, {"id": line_id, **company}, returning="id")
    if fixed.error is not None:
      raise _Refused(_db_error(fixed.error))

  # 9c. Delete every row the calculation derives, one statement per kind. calculation_source is only ever written by the
  # calculation (NULL is manual).
  kinds: list[tuple[str, list[str], dict[str, Any]]] = [
    ("item_type = ANY(CAST(:types AS text[]))", roster_ids, {"types": [*DERIVED_ABSENCE_TYPES, *DERIVED_PREMIUM_TYPES, "oresavrundning"]}),
    ("source_benefit_id IS NOT NULL", roster_ids, {}),
    ("source_recurring_line_id IS NOT NULL", roster_ids, {}),
    ("calculation_source IS NOT NULL", roster_ids, {}),
    ("item_type = 'hourly_salary'", out.hourly_line_refresh_ids, {}),
  ]
  for where, sre_ids, params in kinds:
    if not sre_ids:
      continue
    deleted = await attempt(
      session,
      f"DELETE FROM salary_line_items WHERE salary_run_employee_id = ANY(CAST(CAST(:sre AS text[]) AS uuid[])) AND company_id = :c AND {where}",
      {"sre": sre_ids, "c": ctx.company_id, **params},
    )
    if deleted.error is not None:
      raise _Refused(_db_error(deleted.error))

  # 9d. Every derived row in one insert, in roster order; a column only some rows carry is NULL on the others.
  if out.derived_line_rows:
    columns = list(dict.fromkeys(column for row in out.derived_line_rows for column in row))
    inserted = await insert_many_returning(
      session, "salary_line_items", [{column: row.get(column) for column in columns} for row in out.derived_line_rows], returning="id"
    )
    if inserted.error is not None:
      raise _Refused(_db_error(inserted.error))

  # 9e. The roster rows.
  for sre_id, values in out.roster_writes:
    updated = await update_returning(session, "salary_run_employees", values, {"id": sre_id, **company}, returning="id")
    if updated.error is not None:
      raise _Refused(_db_error(updated.error))


def _warnings(ctx: _RunContext, out: _Outcome, tax_table_source: str) -> list[str]:
  """11. Non-blocking annotations the caller surfaces. The unreadable personnummer first: it is the one that stops the
  run."""
  year = ctx.payment_year
  warnings: list[str | None] = []
  if out.unreadable_personnummer:
    warnings.append(
      f"Personnumret kunde inte läsas för {', '.join(out.unreadable_personnummer)}, så arbetsgivaravgiften, som beror på åldern, är inte beräknad. "
      + "Beräkna om lönekörningen: den kan inte godkännas, bokföras eller deklareras innan dess. Kvarstår felet, kontakta supporten."
    )
  if tax_table_source == "fallback":
    warnings.append(
      f"Skatteverkets skattetabell-API är inte nåbart: beräkningen använder lokal reservdata för {year}. "
      + "Kontrollera att Skatteverket inte publicerat ändringar innan lönekörningen bokförs."
    )
  elif tax_table_source == "mixed":
    warnings.append(
      f"Skatteverkets skattetabell-API svarade bara delvis: vissa skattetabeller kommer från lokal reservdata för {year}. "
      + "Kontrollera att Skatteverket inte publicerat ändringar innan lönekörningen bokförs."
    )
  if out.lakarintyg:
    warnings.append(f"Läkarintyg krävs från och med dag 8: {', '.join(out.lakarintyg)}. Kontrollera att läkarintyg finns innan lönekörningen godkänns.")
  if out.fk_reporting:
    warnings.append(f"Försäkringskassan tar över sjuklön från dag 15: {', '.join(out.fk_reporting)}. Säkerställ att anmälan till FK är gjord.")
  if out.late_days:
    warnings.append(
      f"Dagar från en tidigare period räknas med den här körningens lön, lönetyp, sysselsättningsgrad och schema: {', '.join(out.late_days)}. "
      + "Har något av det ändrats sedan dagarna inträffade, justera skillnaden med en egen rad på lönebeskedet."
    )
    # A correction takes late days only to replace a deduction typed by hand into the paid run it corrects.
    if ctx.run.get("corrects_run_id"):
      warnings.append(
        "Dagarna från en tidigare period dras här i en rättelse av en utbetald körning. Det stämmer bara när samma avdrag redan gjordes för hand "
        + "i den utbetalda körningen och den raden tas bort här; annars ska dagarna dras i nästa ordinarie lönekörning."
      )
  if out.hand_lines_beside_late_days:
    warnings.append(
      "Den handskrivna avdragsraden från den utbetalda körningen finns kvar bredvid dagarna från en tidigare period: "
      + f"{', '.join(out.hand_lines_beside_late_days)}. "
      + "Gäller raden samma dagar, ta bort den och beräkna om, annars dras dagarna två gånger."
    )
  if out.hourly_karens:
    warnings.append(
      f"Karensavdraget för timavlönade bygger på Timmar per vecka hos den anställde: {', '.join(out.hourly_karens)}. "
      + "Är det inte den genomsnittliga veckoarbetstiden, ändra Timmar per vecka och beräkna om."
    )
  warnings.append(double_benefit_adjustment_warning(out.double_benefit_adjustments))
  warnings.append(vaxa_stod_refund_warning(out.vaxa_stod_refunds))
  if out.variable_vacation_pay:
    warnings.append(
      f"Semesterlön för rörliga lönedelar (Semesterlagen 16 a §) har lagts till för {', '.join(out.variable_vacation_pay)}. "
      + "Beloppet bygger på lönekörningarna i Fortknox; ta bort en manuellt inlagd rad för samma ersättning så att den inte betalas två gånger."
    )
  if out.net_repayments:
    warnings.append(
      f"Ett nettolöneavdrag med positivt belopp betalas ut till den anställde som en återbetalning: {', '.join(out.net_repayments)}. "
      + "Ska beloppet dras från lönen, ange det som negativt."
    )
  if out.vacation_days_pay:
    warnings.append(
      f"Semesterlön för uttagna semesterdagar har räknats fram för {', '.join(out.vacation_days_pay)} "
      + "(semestertillägg, semesterlön eller semesterlöneavdrag enligt semesterregeln). En semesterrad med eget belopp räknas inte om; "
      + "ta bort en annan manuellt inlagd rad för samma ersättning så att den inte betalas två gånger."
    )
  return [warning for warning in warnings if warning]
