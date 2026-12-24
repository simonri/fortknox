"""The salary-run calculation (port of src/lib/salary/run-calculation.ts, ported early by salary.api.01).

The dashboard's POST /salary/runs/{id}/calculate and the v1 calculate route share it: load the year's config, the
roster and the tax tables, derive the absence, benefit, recurring, worked-hour and shift-premium rows, run the
engine per employee, then write the line items, the roster results, the run totals and the frozen
calculation_params. Strict: the first per-employee failure aborts with a structured result, so a half-calculated run
never advances (BFL 5 kap). The run's status is not changed here; the routes layer the transition on top.

Every statement runs in its own savepoint (api.accounts.ops.attempt) and answers `{data, error}` as the TS's
supabase-js calls did; the writes whose errors the TS ignored ignore them here too. Amounts are the TS's doubles.
"""

from dataclasses import dataclass, field
from datetime import date, timedelta
from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession

from api.common.js_error import database_error_fields, js_str
from api.common.zod import safe_parse, zod_output
from api.money import js_math_round, round_ore_double, to_double
from api.salary.account_mapping import get_line_item_account
from api.salary.base_salary_line import refresh_run_employee_salary_type, run_monthly_salary_for
from api.salary.benefit_payments import (
  benefit_payment_refusal_details,
  collect_described_lines,
  describe_double_benefit_adjustments,
  double_benefit_adjustment_warning,
  resolve_taxable_benefits,
)
from api.salary.calculated_line_items import DERIVED_ABSENCE_TYPES, DERIVED_PREMIUM_TYPES, VACATION_COMPENSATION_SOURCE, is_calculated_line
from api.salary.calculation_engine import calculate_salary, monthly_base_salary
from api.salary.calculation_policy import SalaryCalculationPolicySchema
from api.salary.derive_absence_line_items import AbsenceInputError, load_and_derive_absence
from api.salary.deviation_period import month_window, run_deviation_window
from api.salary.effective_figures import effective_row
from api.salary.line_item_roles import is_base_salary_display_line, payslip_line_flags
from api.salary.one_off_tax import validate_one_off_tax_line
from api.salary.payroll_config import PayrollConfigMissingError, load_payroll_config, serialize_payroll_config
from api.salary.rows import attempt, insert_many_returning, json_row, json_rows, update_returning
from api.salary.shift_premium_engine import compute_premium_lines, premium_pay_basis
from api.salary.tax_tables import TaxTableUnavailableError, fetch_all_tax_table_rates_for_run
from api.salary.text_rows import RECURRING_TEXT_SORT_ORDER, is_text_row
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


def _line_input(li: dict[str, Any]) -> dict[str, Any]:
  return {
    "itemType": li["item_type"],
    "amount": li["amount"],
    "isTaxable": li["is_taxable"],
    "isAvgiftBasis": li["is_avgift_basis"],
    "isVacationBasis": li["is_vacation_basis"],
    "isGrossDeduction": li["is_gross_deduction"],
    "isNetDeduction": li["is_net_deduction"],
    "benefitType": li.get("benefit_type"),
    "settlesVariableVacationPay": li.get("settles_variable_vacation_pay") is True,
  }


async def _delete(session: AsyncSession, where: str, params: dict[str, Any]) -> Any:
  return (await attempt(session, f"DELETE FROM salary_line_items WHERE {where}", params)).error


async def _insert(session: AsyncSession, rows: list[dict[str, Any]]) -> Any:
  return (await insert_many_returning(session, "salary_line_items", rows, returning="id")).error


_SRE = "salary_run_employee_id = CAST(CAST(:sre AS text) AS uuid)"


async def run_salary_calculation(session: AsyncSession, *, company_id: Any, salary_run_id: str, log: Any, request_id: str | None) -> RunSalaryCalculationResult:
  """The per-employee calculation of a draft run: the updated salary_runs row and the warnings, or the structured
  failure (SALARY_RUN_NOT_FOUND, SALARY_RUN_CALCULATE_FAILED, SALARY_PAYROLL_CONFIG_MISSING, VALIDATION_ERROR,
  SALARY_RUN_TAX_TABLE_MISSING (503) or DATABASE_ERROR)."""
  run_id = salary_run_id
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
    session, "SELECT salary_net_rounding, salary_calculation_policy FROM company_settings WHERE company_id = :c", {"c": company_id}
  )
  if settings_result.error is not None:
    return _db_error(settings_result.error)
  if len(settings_result.rows) > 1:
    return _fail("DATABASE_ERROR", {"message": "JSON object requested, multiple (or no) rows returned"})
  company_settings = json_row(settings_result.rows[0]) if settings_result.rows else None
  round_net_to_whole_krona = bool(company_settings) and company_settings.get("salary_net_rounding") is True  # type: ignore[union-attr]
  stored_policy = company_settings.get("salary_calculation_policy") if company_settings else None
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
    name = f"{js_str(emp.get('first_name'))} {js_str(emp.get('last_name'))}"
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

  # 7. The pay month prorates the fixed salary; the avvikelseperiod (snapshotted on the run) is where the per-day
  # absence and worked-day rows are read from.
  pay_month = month_window(run["period_year"], run["period_month"])
  period_start, period_end = pay_month.start, pay_month.end
  deviation = run_deviation_window(run)

  # 7b. The active shift-premium rules, once per run.
  rules_result = await attempt(session, "SELECT * FROM shift_premium_rules WHERE company_id = :c AND is_active = true ORDER BY ctid", {"c": company_id})
  if rules_result.error is not None:
    return _db_error(rules_result.error)
  premium_rules = json_rows(rules_result)

  total_gross = 0.0
  total_tax = 0.0
  total_net = 0.0
  total_avgifter = 0.0
  total_vacation_accrual = 0.0
  total_employer_cost = 0.0
  lakarintyg_employees: list[str] = []
  fk_reporting_employees: list[str] = []
  double_benefit_adjustments: list[str] = []
  line_flag_fixes: list[tuple[str, dict[str, bool]]] = []
  vaxa_stod_refund_employees: list[str] = []
  unreadable_personnummer_employees: list[str] = []

  # 8. Per employee.
  for sre in run_employees:
    emp = sre.get("employee")
    if not emp:
      continue
    sre_id = str(sre["id"])
    emp_id = str(emp["id"])
    sre_param = {"sre": sre_id}
    employment_type = emp["employment_type"]
    employee_name = f"{js_str(emp.get('first_name'))} {js_str(emp.get('last_name'))}"

    # 8-. A row whose pay type snapshot predates a switch between hourly and monthly pay gets the snapshot and its
    # Grundlön/Timlön line brought in line first. It never had a monthly salary of its own, so it is priced from the
    # employee's, the figure the refresh writes back (crm#1337).
    stale_salary_type = bool(sre.get("salary_type") and emp.get("salary_type") and sre["salary_type"] != emp["salary_type"])
    run_monthly_salary = run_monthly_salary_for(emp) if stale_salary_type else sre.get("monthly_salary")
    if stale_salary_type:
      hourly = emp["salary_type"] == "hourly"
      error = await refresh_run_employee_salary_type(
        session,
        company_id=company_id,
        salary_run_employee_id=sre_id,
        salary_type=emp["salary_type"],
        monthly_salary=run_monthly_salary,
        amount=round_ore_double(_num(emp.get("hourly_rate")) * _num(sre.get("hours_worked"))) if hourly else 0,
        quantity=sre.get("hours_worked") if hourly else None,
        unit_price=emp.get("hourly_rate") if hourly else None,
      )
      if error is not None:
        return _db_error(error)

    # 8a. Absence from the per-day records. The cutover karens adjustment applies only while the 12-month
    # högriskskydd lookback still reaches pre-cutover time.
    opening = opening_by_employee.get(emp_id)
    lookback_start = (date.fromisoformat(deviation.start) - timedelta(days=365)).isoformat()
    karens_adjustment_applies = opening is not None and opening[1] > 0 and lookback_start < opening[0][:10]
    hours_per_week = emp.get("hours_per_week")
    workdays_per_week = emp.get("workdays_per_week")
    hourly_pay = emp["salary_type"] == "hourly"
    try:
      absence = await load_and_derive_absence(
        session,
        company_id=company_id,
        employee_id=emp_id,
        # The pay the deductions come off: a 10 % employee's karensavdrag is taken from 10 % of the salary. Hourly pay
        # has no such salary (a stale one must never be deducted from timlön): its sick pay is priced from the timlön.
        monthly_salary=0 if hourly_pay else degree_adjusted_monthly_salary(run_monthly_salary, emp.get("employment_degree")),
        salary_type="hourly" if hourly_pay else "monthly",
        hourly_rate=emp.get("hourly_rate") if hourly_pay else None,
        payroll_config=config,
        period_start=deviation.start,
        period_end=deviation.end,
        karens_periods_adjustment=opening[1] if karens_adjustment_applies and opening is not None else 0,
        daily_divisor=daily_divisor(workdays_per_week),
        hours_per_day=scheduled_hours_per_day(hours_per_week, workdays_per_week),
        hours_per_week=hours_per_week if hours_per_week is not None and hours_per_week > 0 else 40,
        workdays_per_week=workdays_per_week if workdays_per_week is not None and workdays_per_week > 0 else 5,
        calculation_policy=calculation_policy,
      )
    except AbsenceInputError as err:
      # An input the sick pay cannot be priced without: refuse by name rather than pay 0 kr.
      return _fail("VALIDATION_ERROR", {"issues": [f"{employee_name}: {err}"], "reason": "absence_input_incomplete"})

    # 8b. Worked hours from the calendar (hourly employees, and the shift premiums when rules exist).
    derived_hours_worked: float | None = None
    worked_day_rows: list[dict[str, Any]] = []
    if emp["salary_type"] == "hourly" or premium_rules:
      worked = await attempt(
        session,
        "SELECT hours, work_date, start_time, end_time FROM salary_worked_days WHERE company_id = :c "
        + "AND employee_id = CAST(CAST(:e AS text) AS uuid) AND work_date >= CAST(:s AS text)::date AND work_date <= CAST(:t AS text)::date ORDER BY ctid",
        {"c": company_id, "e": emp_id, "s": deviation.start, "t": deviation.end},
      )
      if worked.error is not None:
        return _db_error(worked.error)
      worked_day_rows = json_rows(worked)
    if emp["salary_type"] == "hourly":
      derived = 0.0
      for d in worked_day_rows:
        derived = js_math_round((derived + _num(d["hours"])) * 100) / 100
      derived_hours_worked = derived
      op_log.info(
        "Derived hours_worked from calendar",
        employeeId=emp_id,
        periodStart=deviation.start,
        periodEnd=deviation.end,
        rowCount=len(worked_day_rows),
        derivedHoursWorked=derived_hours_worked,
      )
      # Refresh the displayed hourly_salary row (its errors were ignored in the TS too).
      hourly_rate = emp.get("hourly_rate") or 0
      if derived_hours_worked > 0 and hourly_rate > 0:
        base_amount = js_math_round(hourly_rate * derived_hours_worked * 100) / 100
        await _delete(session, f"{_SRE} AND item_type = 'hourly_salary'", sre_param)
        await _insert(
          session,
          [
            {
              "salary_run_employee_id": sre_id,
              "company_id": str(company_id),
              "item_type": "hourly_salary",
              "description": "Timlön",
              "quantity": derived_hours_worked,
              "amount": base_amount,
              "is_taxable": True,
              "is_avgift_basis": True,
              "is_vacation_basis": True,
              "is_gross_deduction": False,
              "is_net_deduction": False,
              "account_number": get_line_item_account("hourly_salary"),
              "sort_order": 0,
            }
          ],
        )

    # Refresh the displayed 'Grundlön' row with the engine's own Step 1 (display only; errors ignored as in the TS).
    if emp["salary_type"] == "monthly":
      base_amount = monthly_base_salary(
        {
          "monthlySalary": run_monthly_salary or 0,
          "employmentDegree": emp.get("employment_degree"),
          "employmentStart": emp.get("employment_start"),
          "employmentEnd": emp.get("employment_end"),
          "periodStart": period_start,
          "periodEnd": period_end,
          "calculationPolicy": calculation_policy,
        }
      )
      await update_returning(
        session,
        "salary_line_items",
        {"amount": base_amount},
        {"salary_run_employee_id": sre_id, "company_id": company_id, "item_type": "monthly_salary"},
        returning="id",
      )

    if absence["flagLakarintyg"]:
      lakarintyg_employees.append(employee_name)
    if absence["flagFkReporting"]:
      fk_reporting_employees.append(employee_name)

    # 8c. Replace the derived absence rows.
    error = await _delete(session, f"{_SRE} AND item_type = ANY(CAST(:types AS text[]))", {**sre_param, "types": list(DERIVED_ABSENCE_TYPES)})
    if error is not None:
      return _db_error(error)

    # 8d. Benefit rows from employee_benefits valid on the payment date.
    benefits = await attempt(
      session,
      "SELECT id, benefit_type, description, monthly_value FROM employee_benefits WHERE employee_id = CAST(CAST(:e AS text) AS uuid) "
      + "AND company_id = :c AND is_active = true AND valid_from <= CAST(:p AS text)::date "
      + "AND (valid_to IS NULL OR valid_to >= CAST(:p AS text)::date) ORDER BY ctid",
      {"e": emp_id, "c": company_id, "p": payment_date},
    )
    if benefits.error is not None:
      return _db_error(benefits.error)
    error = await _delete(session, f"{_SRE} AND source_benefit_id IS NOT NULL", sre_param)
    if error is not None:
      return _db_error(error)

    derived_benefit_rows: list[dict[str, Any]] = []
    for b in json_rows(benefits):
      value = b.get("monthly_value")
      if not (value is not None and value > 0):
        continue
      item_type = BENEFIT_TYPE_TO_LINE_ITEM.get(b["benefit_type"], "benefit_other")
      derived_benefit_rows.append(
        {
          "salary_run_employee_id": sre_id,
          "company_id": str(company_id),
          "item_type": item_type,
          "description": b["description"],
          "quantity": 1,
          "amount": js_math_round(value * 100) / 100,
          "is_taxable": True,
          "is_avgift_basis": True,
          "is_vacation_basis": False,
          "is_gross_deduction": False,
          "is_net_deduction": False,
          "account_number": get_line_item_account(item_type, employment_type),
          "sort_order": 200 + len(derived_benefit_rows),
          "source_benefit_id": b["id"],
        }
      )
    if derived_benefit_rows:
      error = await _insert(session, derived_benefit_rows)
      if error is not None:
        return _db_error(error)

    # 8d3. Recurring rows from employee_recurring_lines; valid_to is filtered here, as in the TS. A text row is copied
    # as words only and sorts directly under the base salary row.
    recurring = await attempt(
      session,
      "SELECT id, item_type, description, amount, account_number, benefit_type, valid_to FROM employee_recurring_lines "
      + "WHERE employee_id = CAST(CAST(:e AS text) AS uuid) AND company_id = :c AND is_active = true AND valid_from <= CAST(:p AS text)::date ORDER BY ctid",
      {"e": emp_id, "c": company_id, "p": payment_date},
    )
    if recurring.error is not None:
      return _db_error(recurring.error)
    active_recurring = [r for r in json_rows(recurring) if not r.get("valid_to") or r["valid_to"] >= payment_date]
    error = await _delete(session, f"{_SRE} AND source_recurring_line_id IS NOT NULL", sre_param)
    if error is not None:
      return _db_error(error)
    derived_recurring_rows: list[dict[str, Any]] = []
    text_idx = 0
    for idx, r in enumerate(active_recurring):
      is_text = is_text_row(r)
      derived_recurring_rows.append(
        {
          "salary_run_employee_id": sre_id,
          "company_id": str(company_id),
          "item_type": r["item_type"],
          "description": r["description"],
          "quantity": None if is_text else 1,
          "amount": 0 if is_text else round_ore_double(_num(r["amount"])),
          **payslip_line_flags(r["item_type"]),
          "account_number": None if is_text else r.get("account_number") or get_line_item_account(r["item_type"], employment_type),
          # The benefit a payment row pays for travels with the payslip row: the engine and the AGI read it there.
          "benefit_type": r.get("benefit_type"),
          "sort_order": RECURRING_TEXT_SORT_ORDER + text_idx if is_text else 250 + idx,
          "source_recurring_line_id": r["id"],
        }
      )
      text_idx += is_text
    if derived_recurring_rows:
      error = await _insert(session, derived_recurring_rows)
      if error is not None:
        return _db_error(error)

    if absence["lineItems"]:
      rows = [
        {
          "salary_run_employee_id": sre_id,
          "company_id": str(company_id),
          "item_type": li["item_type"],
          "description": li["description"],
          "quantity": li["quantity"],
          "amount": js_math_round(li["amount"] * 100) / 100,
          "is_taxable": li["is_taxable"],
          "is_avgift_basis": li["is_avgift_basis"],
          "is_vacation_basis": li["is_vacation_basis"],
          "is_gross_deduction": li["is_gross_deduction"],
          "is_net_deduction": False,
          "account_number": get_line_item_account(li["item_type"]),
          "sort_order": 100 + idx,
        }
        for idx, li in enumerate(absence["lineItems"])
      ]
      error = await _insert(session, rows)
      if error is not None:
        return _db_error(error)

    # 8d2. Shift-premium rows (OB-tillägg, övertid 50/100) on the employee's effective hourly rate.
    error = await _delete(session, f"{_SRE} AND item_type = ANY(CAST(:types AS text[]))", {**sre_param, "types": list(DERIVED_PREMIUM_TYPES)})
    if error is not None:
      return _db_error(error)
    derived_premium_rows: list[dict[str, Any]] = []
    if premium_rules and worked_day_rows:
      pay = premium_pay_basis(
        {
          "salary_type": emp["salary_type"],
          "hourly_rate": emp.get("hourly_rate"),
          "monthly_salary": run_monthly_salary,
          "employment_degree": emp.get("employment_degree"),
          "hours_per_week": hours_per_week,
        }
      )
      shifts = [
        {"work_date": row["work_date"], "hours": _num(row["hours"]), "start_time": row["start_time"], "end_time": row["end_time"]} for row in worked_day_rows
      ]
      premium_lines = compute_premium_lines(employee_id=emp_id, base_hourly_rate=pay.hourly_rate, worked_days=shifts, rules=premium_rules)
      derived_premium_rows = [
        {
          "salary_run_employee_id": sre_id,
          "company_id": str(company_id),
          "item_type": line["itemType"],
          "description": line["description"],
          "quantity": line["hours"],
          "amount": line["amount"],
          "is_taxable": True,
          "is_avgift_basis": True,
          "is_vacation_basis": True,
          "is_gross_deduction": False,
          "is_net_deduction": False,
          "account_number": get_line_item_account(line["itemType"], employment_type),
          "sort_order": 300 + idx,
        }
        for idx, line in enumerate(premium_lines)
      ]
      if derived_premium_rows:
        error = await _insert(session, derived_premium_rows)
        if error is not None:
          return _db_error(error)

    # 8e. The line items fed to the engine: the manual rows (everything the calculation derives was re-derived
    # above) plus the fresh derivations.
    stored_lines: list[dict[str, Any]] = sre.get("line_items") or []
    # A base salary line of the row's pay type, or of the one it had before a switch, is display only; a text row is
    # words only and never reaches the engine.
    pay_types = [emp["salary_type"], sre.get("salary_type")]
    manual_line_items: list[dict[str, Any]] = []
    for li in stored_lines:
      if is_calculated_line(li) or is_text_row(li) or is_base_salary_display_line(li["item_type"], pay_types):
        continue
      # The type's flags, not the stored ones: a row written before the line commands derived them keeps its type's
      # meaning, and is stored right again (step 8j) for the booking and the reports that read the row.
      flags = payslip_line_flags(li["item_type"])
      if any(li.get(flag) is not value for flag, value in flags.items()):
        line_flag_fixes.append((li["id"], flags))
      manual_line_items.append({**_line_input({**li, **flags}), "oneOffTaxPercent": li.get("one_off_tax_percent")})
    line_items = [
      *manual_line_items,
      *({**_line_input({**li, "is_net_deduction": False})} for li in absence["lineItems"]),
      *(_line_input(row) for row in derived_benefit_rows),
      *(_line_input(row) for row in derived_premium_rows),
      *(_line_input(row) for row in derived_recurring_rows if not is_text_row(row)),
    ]

    # 8e2. An employee's payment for a benefit lowers the taxable förmånsvärde; a payslip that cannot say which
    # benefit it is for is refused by name. A same-amount bruttolöneavdrag only warns.
    resolution = resolve_taxable_benefits([{"item_type": li["itemType"], "amount": li["amount"], "benefit_type": li["benefitType"]} for li in line_items])
    if not resolution.ok or resolution.benefits is None:
      return _fail("VALIDATION_ERROR", benefit_payment_refusal_details(employee_name, resolution.error or ""))
    double_benefit_adjustments += describe_double_benefit_adjustments(
      employee_name, collect_described_lines(stored_lines, derived_recurring_rows), resolution.benefits
    )

    # 8f. The engine.
    hours_worked = derived_hours_worked if derived_hours_worked is not None and derived_hours_worked > 0 else (sre.get("hours_worked") or None)
    result = calculate_salary(
      {
        "employmentType": employment_type,
        "salaryType": emp["salary_type"],
        "monthlySalary": run_monthly_salary or 0,
        "hourlyRate": emp.get("hourly_rate") or None,
        "hoursWorked": hours_worked,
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
        "paymentDate": payment_date,
        "vacationRule": emp.get("vacation_rule"),
        "vacationDaysPerYear": emp.get("vacation_days_per_year"),
        "semestertillaggRate": emp.get("semestertillagg_rate"),
        "vacationPayRate": emp.get("vacation_pay_rate"),
        # Hourly pay's semesterlönegrundande frånvaro (SemL 16 b §).
        "qualifyingAbsenceHours": absence["qualifyingAbsenceHours"] or None,
        "dailyDivisor": daily_divisor(workdays_per_week),
        "vaxaStodEligible": emp.get("vaxa_stod_eligible"),
        "vaxaStodStart": emp.get("vaxa_stod_start"),
        "vaxaStodEnd": emp.get("vaxa_stod_end"),
        "lineItems": line_items,
        "periodStart": period_start,
        "periodEnd": period_end,
        "employmentStart": emp.get("employment_start"),
        "employmentEnd": emp.get("employment_end"),
        "roundNetToWholeKrona": round_net_to_whole_krona,
        "calculationPolicy": calculation_policy,
      },
      config,
      [dict(r) for r in tax_rates],
    )
    if result["vaxaStodRefund"]:
      vaxa_stod_refund_employees.append(employee_name)
    if result["personnummerUnreadable"]:
      unreadable_personnummer_employees.append(employee_name)

    vacation_days = 0.0
    for li in stored_lines:
      if li.get("item_type") == "vacation":
        vacation_days += li.get("quantity") or 0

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
    effective_tax, effective_net = effective.tax_withheld, effective.net_salary

    # 8g. Replace the engine's own semesterersättning row (matched by provenance: a hand-entered one survives).
    error = await _delete(
      session,
      f"{_SRE} AND company_id = :c AND item_type = 'semesterersattning' AND calculation_source = :source",
      {**sre_param, "c": company_id, "source": VACATION_COMPENSATION_SOURCE},
    )
    if error is not None:
      return _db_error(error)
    if result["vacationCompensation"] > 0:
      error = await _insert(
        session,
        [
          {
            "salary_run_employee_id": sre_id,
            "company_id": str(company_id),
            "item_type": "semesterersattning",
            "calculation_source": VACATION_COMPENSATION_SOURCE,
            "description": "Semesterersättning",
            "quantity": 1,
            "amount": js_math_round(result["vacationCompensation"] * 100) / 100,
            "is_taxable": True,
            "is_avgift_basis": True,
            "is_vacation_basis": False,
            "is_gross_deduction": False,
            "is_net_deduction": False,
            "account_number": get_line_item_account("semesterersattning", employment_type),
            "sort_order": 50,
          }
        ],
      )
      if error is not None:
        return _db_error(error)

    # 8h. Replace the öresavrundning row (deleted unconditionally so toggling the setting off leaves nothing stale).
    error = await _delete(session, f"{_SRE} AND item_type = 'oresavrundning'", sre_param)
    if error is not None:
      return _db_error(error)
    if result["netRounding"] != 0:
      error = await _insert(
        session,
        [
          {
            "salary_run_employee_id": sre_id,
            "company_id": str(company_id),
            "item_type": "oresavrundning",
            "description": "Öresavrundning",
            "quantity": 1,
            "amount": js_math_round(result["netRounding"] * 100) / 100,
            "is_taxable": False,
            "is_avgift_basis": False,
            "is_vacation_basis": False,
            "is_gross_deduction": False,
            "is_net_deduction": False,
            "account_number": get_line_item_account("oresavrundning", employment_type),
            "sort_order": 900,
          }
        ],
      )
      if error is not None:
        return _db_error(error)

    # 8i. The roster row, last; calendar-derived hours mirror into hours_worked.
    ytd = ytd_by_employee.get(str(sre["employee_id"]))
    prior_net = ytd["net"] if ytd is not None else 0.0
    updated = await update_returning(
      session,
      "salary_run_employees",
      {
        "salary_type": emp["salary_type"],
        "hours_worked": hours_worked if derived_hours_worked is not None and derived_hours_worked > 0 else sre.get("hours_worked"),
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
        "tax_table_year": payment_year,
        "sick_days": absence["aggregated"]["sickDays"],
        "vab_days": absence["aggregated"]["vabDays"],
        "parental_days": absence["aggregated"]["parentalDays"],
        "vacation_days_taken": vacation_days,
        # The proof of a calculation (calculation_state). Without a readable personnummer the avgifter are a
        # placeholder, so the row gets none: review, approval, booking and the AGI refuse it until one can read it.
        "calculation_breakdown": None if result["personnummerUnreadable"] else {"steps": result["steps"]},
        "ytd_gross": round_ore_double(((ytd["gross"] if ytd else 0) or 0) + result["grossSalary"]),
        "ytd_tax": round_ore_double(((ytd["tax"] if ytd else 0) or 0) + effective_tax),
        "ytd_net": None if prior_net is None else round_ore_double(prior_net + effective_net),
      },
      {"id": sre_id},
      returning="id",
    )
    if updated.error is not None:
      return _db_error(updated.error)

    total_gross += result["grossSalary"]
    total_tax += effective_tax
    total_net += effective_net
    total_avgifter += effective.avgifter_amount
    total_vacation_accrual += result["vacationAccrual"]
    total_employer_cost += effective.employer_cost

  # 8j. Stored flags that were not the type's. The booking reads them, so a row that stays wrong fails the calculation.
  for line_id, flags in line_flag_fixes:
    fixed = await update_returning(session, "salary_line_items", flags, {"id": line_id, "company_id": company_id}, returning="id")
    if fixed.error is not None:
      return _db_error(fixed.error)

  # 9. Run totals and the frozen calculation_params, with the conventions the run was calculated with.
  updated_run = await update_returning(
    session,
    "salary_runs",
    {
      "total_gross": _r(total_gross),
      "total_tax": _r(total_tax),
      "total_net": _r(total_net),
      "total_avgifter": _r(total_avgifter),
      "total_vacation_accrual": _r(total_vacation_accrual),
      "total_employer_cost": _r(total_employer_cost),
      "calculation_params": {**serialize_payroll_config(config), "salary_calculation_policy": calculation_policy},
    },
    {"id": run_id, "company_id": company_id},
  )
  if updated_run.error is not None:
    return _db_error(updated_run.error)
  if len(updated_run.rows) != 1:
    return _fail("DATABASE_ERROR", {"message": "JSON object requested, multiple (or no) rows returned"})

  # 10. Non-blocking warnings.
  warnings: list[str] = []
  # First: it is the one warning that stops the run.
  if unreadable_personnummer_employees:
    warnings.append(
      f"Personnumret kunde inte läsas för {', '.join(unreadable_personnummer_employees)}, så arbetsgivaravgiften, som beror på åldern, är inte beräknad. "
      + "Beräkna om lönekörningen: den kan inte godkännas, bokföras eller deklareras innan dess. Kvarstår felet, kontakta supporten."
    )
  if tax_table_source == "fallback":
    warnings.append(
      f"Skatteverkets skattetabell-API är inte nåbart: beräkningen använder lokal reservdata för {payment_year}. "
      + "Kontrollera att Skatteverket inte publicerat ändringar innan lönekörningen bokförs."
    )
  elif tax_table_source == "mixed":
    warnings.append(
      f"Skatteverkets skattetabell-API svarade bara delvis: vissa skattetabeller kommer från lokal reservdata för {payment_year}. "
      + "Kontrollera att Skatteverket inte publicerat ändringar innan lönekörningen bokförs."
    )
  if lakarintyg_employees:
    warnings.append(f"Läkarintyg krävs från och med dag 8: {', '.join(lakarintyg_employees)}. Kontrollera att läkarintyg finns innan lönekörningen godkänns.")
  if fk_reporting_employees:
    warnings.append(f"Försäkringskassan tar över sjuklön från dag 15: {', '.join(fk_reporting_employees)}. Säkerställ att anmälan till FK är gjord.")
  double_warning = double_benefit_adjustment_warning(double_benefit_adjustments)
  if double_warning:
    warnings.append(double_warning)
  vaxa_warning = vaxa_stod_refund_warning(vaxa_stod_refund_employees)
  if vaxa_warning:
    warnings.append(vaxa_warning)

  op_log.info("salary calculation complete", requestId=request_id, salaryRunId=run_id, warningCount=len(warnings), taxTableSource=tax_table_source)
  return RunSalaryCalculationResult(ok=True, run=json_row(updated_run.rows[0]), warnings=warnings)
