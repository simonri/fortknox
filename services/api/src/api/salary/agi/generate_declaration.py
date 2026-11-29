"""AGI XML generation and persistence (port of src/lib/salary/agi/generate-declaration.ts): load the run, roster and
per-day VAB/parental absence, build the XML, upsert the agi_declarations row (correction-aware), stamp
salary_runs.agi_generated_at and emit agi.generated. Generating does NOT complete the arbetsgivardeklaration
deadline: SFL 26 kap. counts the declaration only once it has come in to Skatteverket.

Per agi-filing.md: FK570 stays constant per employee (a correction resubmits with the same number); the XML is
räkenskapsinformation (7-year retention, BFL 7 kap).
"""

import re
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession

from api.common.js_error import database_error_fields, js_str, js_trim
from api.events.bus import event_bus
from api.events.types import AgiGenerated, event
from api.money import to_double, truncate_to_whole_kronor
from api.salary.agi.reporting_period import agi_reporting_period, format_agi_period_dashed
from api.salary.agi.xml_generator import AGIIncompleteDataError, AGIPayloadTooLargeError, build_individuppgifter_snapshot, generate_agi_xml
from api.salary.benefit_payments import TaxableBenefits, resolve_taxable_benefits, stale_benefit_total_refusal
from api.salary.declared_avgifter import compute_declared_avgifter_with_overrides, is_f_skatt_status, resolve_declared_avgifter_params
from api.salary.deviation_period import run_deviation_window
from api.salary.rows import attempt, insert_returning, json_row, json_rows, sqlstate, update_returning
from api.salary.vaxa_stod import VAXA_STOD_AGI_FIELDS_RETIRED_FROM

ELIGIBLE_STATUSES = ("review", "approved", "paid", "booked", "corrected")

_UUID = re.compile(r"^[0-9a-f]{8}-[0-9a-f]{4}-[1-8][0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}$|^0{8}-0{4}-0{4}-0{4}-0{12}$", re.IGNORECASE)

# A tombstoned IU's benefits are never emitted.
NO_BENEFITS = TaxableBenefits()


@dataclass
class AgiDeclarationResult:
  ok: bool
  code: str | None = None
  details: Any = None
  status: int | None = None
  xml: str = ""
  agi_declaration_id: str = ""
  period_year: int = 0
  period_month: int = 0
  employee_count: int = 0
  is_correction: bool = False
  totals: dict[str, Any] = field(default_factory=dict)
  org_number: str = ""


def _failure(code: str, details: Any = None, status: int | None = None) -> AgiDeclarationResult:
  return AgiDeclarationResult(ok=False, code=code, details=details, status=status)


# ── SalaryRunEmployeeRowSchema (the zod schema the TS validated each joined row with) ──────────────────────────────


def _is_number(v: Any) -> bool:
  return isinstance(v, int | float) and not isinstance(v, bool) and v == v


def _row_issue_paths(raw: Any) -> list[str]:
  """The paths zod reported for a row that does not match the schema, in its key order."""
  if not isinstance(raw, dict):
    return [""]
  paths: list[str] = []

  def number(key: str, value: Any, *, optional: bool, prefix: str = "") -> None:
    if optional and value is None:
      return
    if not _is_number(value):
      paths.append(f"{prefix}{key}")

  employee_id = raw.get("employee_id")
  if not isinstance(employee_id, str) or not _UUID.match(employee_id):
    paths.append("employee_id")
  for key, optional in (
    ("monthly_salary", True),
    ("gross_salary", False),
    ("benefit_values", True),
    ("tax_withheld", False),
    ("tax_withheld_override", True),
    ("avgifter_basis", False),
    ("avgifter_basis_override", True),
    ("avgifter_amount", False),
    ("avgifter_amount_override", True),
    ("avgifter_rate", False),
  ):
    number(key, raw.get(key), optional=optional)
  if raw.get("avgifter_category") is not None and not isinstance(raw.get("avgifter_category"), str):
    paths.append("avgifter_category")
  for key in ("removed_from_agi", "benefits_adjusted"):
    if raw.get(key) is not None and not isinstance(raw.get(key), bool):
      paths.append(key)
  for key in ("sick_days", "vab_days", "parental_days"):
    number(key, raw.get(key), optional=True)

  emp = raw.get("employee")
  if emp is not None:
    if not isinstance(emp, dict):
      paths.append("employee")
    else:
      pnr = emp.get("personnummer")
      if not isinstance(pnr, str) or len(pnr) < 1:
        paths.append("employee.personnummer")
      spec = emp.get("specification_number")
      if not _is_number(spec) or spec != int(spec) or spec < 1:
        paths.append("employee.specification_number")
      if not isinstance(emp.get("f_skatt_status"), str):
        paths.append("employee.f_skatt_status")
      number("monthly_salary", emp.get("monthly_salary"), optional=True, prefix="employee.")
      housing = emp.get("housing_benefit_type")
      if housing is not None and housing not in ("smahus", "ej_smahus"):
        paths.append("employee.housing_benefit_type")
  elif "employee" not in raw:
    paths.append("employee")

  items = raw.get("line_items")
  if items is not None:
    if not isinstance(items, list):
      paths.append("line_items")
    else:
      for i, li in enumerate(items):
        if not isinstance(li, dict):
          paths.append(f"line_items.{i}")
          continue
        if not isinstance(li.get("item_type"), str):
          paths.append(f"line_items.{i}.item_type")
        number("amount", li.get("amount"), optional=True, prefix=f"line_items.{i}.")
        number("quantity", li.get("quantity"), optional=True, prefix=f"line_items.{i}.")
  return paths


def _sum_line_item_amounts(line_items: list[dict[str, Any]], types: tuple[str, ...]) -> float:
  total = 0.0
  for li in line_items:
    if li.get("item_type") in types:
      total += to_double(li.get("amount") or 0)
  return total


def _is_f_skatt_row(sre: dict[str, Any]) -> bool:
  """F-skatt compensation never reaches the avgifter aggregates, overrides included."""
  return is_f_skatt_status((sre.get("employee") or {}).get("f_skatt_status"))


def _coalesce(value: Any, fallback: Any) -> Any:
  return value if value is not None else fallback


def _iso_now() -> str:
  now = datetime.now(UTC)
  return now.strftime("%Y-%m-%dT%H:%M:%S.") + f"{now.microsecond // 1000:03d}Z"


async def generate_agi_declaration(
  session: AsyncSession, *, company_id: Any, user_id: Any, user_email: str | None, salary_run_id: str, log: Any, request_id: str
) -> AgiDeclarationResult:
  op_log = log.bind(salaryRunId=salary_run_id)

  # 1. Run + status precheck.
  found = await attempt(
    session, "SELECT * FROM salary_runs WHERE id = CAST(CAST(:id AS text) AS uuid) AND company_id = :c", {"id": salary_run_id, "c": company_id}
  )
  if found.error is not None or len(found.rows) != 1:
    return _failure("SALARY_RUN_NOT_FOUND")
  run = json_row(found.rows[0])
  if run["status"] not in ELIGIBLE_STATUSES:
    return _failure("AGI_GENERATE_NOT_BOOKABLE", {"current_status": run["status"], "eligible_statuses": list(ELIGIBLE_STATUSES)})

  # The redovisningsperiod is the PAYOUT month (kontantprincipen).
  agi_period = agi_reporting_period(run)

  # 2. Company, settings and profile (the contact details).
  def one(result: Any) -> dict[str, Any] | None:
    return json_row(result.rows[0]) if result.error is None and len(result.rows) == 1 else None

  company = one(await attempt(session, "SELECT name, org_number FROM companies WHERE id = :c", {"c": company_id}))
  if company is None:
    return _failure("COMPANY_NOT_FOUND")
  settings = one(await attempt(session, "SELECT company_name, org_number, phone, email FROM company_settings WHERE company_id = :c", {"c": company_id}))
  profile = one(await attempt(session, "SELECT full_name, email FROM profiles WHERE id = :u", {"u": user_id}))

  # 3. Roster with line items.
  roster = await attempt(
    session,
    """
      SELECT to_jsonb(sre) || jsonb_build_object(
        'employee', (SELECT jsonb_build_object('personnummer', e.personnummer, 'specification_number', e.specification_number,
                       'f_skatt_status', e.f_skatt_status, 'monthly_salary', e.monthly_salary,
                       'housing_benefit_type', e.housing_benefit_type)
                     FROM employees e WHERE e.id = sre.employee_id),
        'line_items', coalesce((SELECT jsonb_agg(to_jsonb(li) ORDER BY li.ctid) FROM salary_line_items li
                                WHERE li.salary_run_employee_id = sre.id), '[]'::jsonb)
      ) AS row
      FROM salary_run_employees sre
      WHERE sre.salary_run_id = CAST(CAST(:id AS text) AS uuid) AND sre.company_id = :c
      ORDER BY sre.created_at, sre.ctid
    """,
    {"id": salary_run_id, "c": company_id},
  )
  # An empty roster is valid (a nolldeklaration); only a failed query is an error.
  if roster.error is not None:
    return _failure("SALARY_RUN_NO_EMPLOYEES")
  run_employees = [r["row"] for r in json_rows(roster)]

  # 4. The input shapes. The employer name follows the current company name.
  settings = settings or {}
  profile = profile or {}
  company_name = settings.get("company_name") or company.get("name")
  company_data = {
    "orgNumber": js_trim(settings.get("org_number") or company.get("org_number") or ""),
    "companyName": company_name,
    "periodYear": agi_period.period_year,
    "periodMonth": agi_period.period_month,
    "contactName": js_trim(profile.get("full_name") or company_name or ""),
    "contactPhone": js_trim(settings.get("phone") or ""),
    "contactEmail": js_trim(settings.get("email") or profile.get("email") or user_email or ""),
  }

  # Per-day VAB and parental absence (sick days go to Försäkringskassan) from the run's avvikelseperiod, the window
  # the calculation deducted from.
  window = run_deviation_window(run)
  employee_ids = [sre["employee_id"] for sre in run_employees if sre.get("employee_id")]
  absence_by_employee: dict[str, list[dict[str, Any]]] = {}
  if employee_ids:
    absence = await attempt(
      session,
      """
        SELECT employee_id, absence_date, absence_type, hours, franvaro_specifikationsnummer FROM salary_absence_days
        WHERE company_id = :c AND absence_type IN ('vab', 'parental')
          AND absence_date >= CAST(CAST(:s AS text) AS date) AND absence_date <= CAST(CAST(:e AS text) AS date)
          AND employee_id::text = ANY(CAST(:ids AS text[]))
      """,
      {"c": company_id, "s": window.start, "e": window.end, "ids": [str(i) for i in employee_ids]},
    )
    for row in json_rows(absence) if absence.error is None else []:
      # Defensive: a row without its number is skipped rather than emitted as a colliding 0.
      if row.get("franvaro_specifikationsnummer") is None:
        continue
      absence_by_employee.setdefault(row["employee_id"], []).append(
        {
          "date": row["absence_date"],
          "type": row["absence_type"],
          "hours": to_double(row["hours"] if row.get("hours") is not None else 8),
          "specifikationsnummer": row["franvaro_specifikationsnummer"],
        }
      )

  # The joined rows are validated up front, so a malformed row is a clean refusal instead of wrong flags later.
  for idx, raw in enumerate(run_employees):
    issues = _row_issue_paths(raw)
    if issues:
      raise AGIIncompleteDataError(
        f"salary_run_employees rad {idx} har ogiltig form (saknar/felaktiga fält: {', '.join(issues)}). "
        + "Detta blockerar AGI-generering eftersom Skatteverket annars skulle få bogus värden "
        + "(till exempel emitterade flaggor eller specifikationsnummer = 0).",
        ["salary_run_employees"],
      )
  parsed_rows = run_employees

  # The förmånsvärde Skatteverket gets is the value after what the employee paid, the one the engine taxed.
  row_benefits: list[TaxableBenefits] = []
  for sre in parsed_rows:
    if sre.get("removed_from_agi"):
      row_benefits.append(NO_BENEFITS)
      continue
    emp = sre.get("employee") or {}
    who = f"Anställd {js_str(emp['specification_number']) if emp.get('specification_number') is not None else '?'}"
    if sre.get("avgifter_category") == "vaxa_stod" and agi_period.period_year * 100 + agi_period.period_month >= VAXA_STOD_AGI_FIELDS_RETIRED_FROM:
      return _failure(
        "AGI_INCOMPLETE_DATA",
        {
          "missing_fields": ["avgifter_category"],
          "message": f"{who}: arbetsgivaravgifterna är beräknade med växa-stödets nedsatta sats, som inte gäller från "
          + "redovisningsperiod 2026-01 (Lag 2025:1334). Räkna om lönekörningen så att fulla avgifter redovisas, "
          + "och ansök om växa-stöd hos Skatteverket i efterhand.",
        },
      )
    resolution = resolve_taxable_benefits([{"item_type": li["item_type"], "amount": li.get("amount") or 0} for li in sre.get("line_items") or []])
    if not resolution.ok or resolution.benefits is None:
      return _failure("AGI_INCOMPLETE_DATA", {"missing_fields": ["line_items"], "message": f"{who}: {resolution.error}"})
    stale = stale_benefit_total_refusal(
      who=who,
      period_year=run["period_year"],
      period_month=run["period_month"],
      document="arbetsgivardeklarationen",
      stored_benefit_values=sre.get("benefit_values"),
      benefits=resolution.benefits,
    )
    if stale:
      return _failure("AGI_INCOMPLETE_DATA", {"missing_fields": ["benefit_values"], "message": stale})
    row_benefits.append(resolution.benefits)

  employee_data: list[dict[str, Any]] = []
  for row_idx, sre in enumerate(parsed_rows):
    emp = sre.get("employee")
    line_items = sre.get("line_items") or []
    benefits = row_benefits[row_idx]
    reduction, taxable = benefits.reduction, benefits.taxable_by_type

    def reduced(item_type: str, historical: float, *, reduction: float = reduction, taxable: dict[str, float] = taxable) -> float:
      return taxable[item_type] if reduction > 0 and item_type in taxable else historical

    benefit_car = reduced("benefit_car", _sum_line_item_amounts(line_items, ("benefit_car",)))
    benefit_fuel = _sum_line_item_amounts(line_items, ("benefit_fuel",))
    benefit_housing = reduced("benefit_housing", _sum_line_item_amounts(line_items, ("benefit_housing",)))
    # FK015 kostförmån has its own field, never folded into FK012.
    benefit_meals = reduced("benefit_meals", _sum_line_item_amounts(line_items, ("benefit_meals",)))
    # FK012 is the catch-all (bike, wellness, other) plus the housing krona-amount (FK041/FK043 are flags).
    fk012_types = ("benefit_bike", "benefit_wellness", "benefit_other")
    if reduction > 0:
      fk012 = 0.0
      for t in fk012_types:
        fk012 += taxable.get(t, 0.0)
    else:
      fk012 = _sum_line_item_amounts(line_items, fk012_types)
    benefit_other = fk012 + benefit_housing

    housing_benefit = None
    if benefit_housing > 0:
      housing_benefit = (emp or {}).get("housing_benefit_type") or "ej_smahus"

    absence_events = absence_by_employee.get(sre["employee_id"])
    f_skatt = _is_f_skatt_row(sre)
    # Advanced-mode overrides set during review flow into the filed declaration; F-skatt rows ignore avgifter ones.
    effective_tax = _coalesce(sre.get("tax_withheld_override"), sre["tax_withheld"])
    effective_basis = 0 if f_skatt else _coalesce(sre.get("avgifter_basis_override"), sre["avgifter_basis"])
    data: dict[str, Any] = {
      "personnummer": (emp or {}).get("personnummer") or "",
      "specificationNumber": _coalesce((emp or {}).get("specification_number"), 0),
      "removed": bool(sre.get("removed_from_agi")),
      "grossSalary": 0 if f_skatt else sre["gross_salary"],
      "taxWithheld": effective_tax,
      "avgifterBasis": effective_basis,
      "benefitsAdjusted": bool(sre.get("benefits_adjusted")),
    }
    if f_skatt:
      # F-skatt payees: cash to FK131 only, benefits to the ej-UlagSA variants.
      data["fSkattPayment"] = sre["gross_salary"]
      data["benefitsExcludedFromSAUnderlag"] = True
    for key, value in (("benefitCar", benefit_car), ("benefitFuel", benefit_fuel), ("benefitMeals", benefit_meals), ("benefitOther", benefit_other)):
      if value > 0:
        data[key] = value
    if housing_benefit is not None:
      data["housingBenefit"] = housing_benefit
    for key, column in (("sickDays", "sick_days"), ("vabDays", "vab_days"), ("parentalDays", "parental_days")):
      if (sre.get(column) or 0) > 0:
        data[key] = sre[column]
    if absence_events:
      data["absenceEvents"] = absence_events
    employee_data.append(data)

  # An IU is filed only for someone who received something; borttag tombstones are always kept.
  def reportable(e: dict[str, Any]) -> bool:
    return (
      e["removed"] is True
      or any(to_double(e.get(k) or 0) > 0 for k in ("grossSalary", "taxWithheld", "fSkattPayment", "benefitCar", "benefitFuel", "benefitMeals", "benefitOther"))
      or e.get("housingBenefit") is not None
      or any((e.get(k) or 0) > 0 for k in ("sickDays", "vabDays", "parentalDays"))
      or len(e.get("absenceEvents") or []) > 0
    )

  employee_data = [e for e in employee_data if reportable(e)]

  # 5. Totals: the whole-krona declared avgifter, computed as Skatteverket does from the FILED per-IU underlag (basis
  # overrides never reach the IU fields); an amount override contributes its manual amount per category. Removed
  # (FK205) rows are tombstones and contribute nothing.
  active = [sre for sre in parsed_rows if not sre.get("removed_from_agi")]

  def effective_row_basis(sre: dict[str, Any]) -> float:
    return 0.0 if _is_f_skatt_row(sre) else to_double(_coalesce(sre.get("avgifter_basis_override"), sre["avgifter_basis"]) or 0)

  declared_rows = []
  for sre in active:
    overridden = not _is_f_skatt_row(sre) and sre.get("avgifter_amount_override") is not None
    declared_rows.append(
      {
        "basis": effective_row_basis(sre) if overridden else 0.0 if _is_f_skatt_row(sre) else to_double(sre["avgifter_basis"] or 0),
        "rate": sre["avgifter_rate"],
        "category": sre.get("avgifter_category"),
        "overrideAmount": sre["avgifter_amount_override"] if overridden else None,
      }
    )
  declared = compute_declared_avgifter_with_overrides(declared_rows, resolve_declared_avgifter_params(run.get("calculation_params")))

  # FK497 is the sum of the per-IU truncated FK001 on active IUs.
  total_tax = 0.0
  for sre in active:
    total_tax += to_double(truncate_to_whole_kronor(_coalesce(sre.get("tax_withheld_override"), sre["tax_withheld"]) or 0))
  totals = {
    "totalTax": total_tax,
    "totalAvgifterBasis": declared.total_underlag,
    "totalAvgifterAmount": declared.total_amount,
    "avgifterByCategory": declared.by_category,
  }

  # A soft deadline breadcrumb: a future period, or one more than 13 months back.
  now = datetime.now(UTC)
  current_ym = now.year * 100 + now.month
  period_ym = agi_period.period_year * 100 + agi_period.period_month
  if period_ym > current_ym:
    op_log.warning("AGI generated for future period", companyId=str(company_id), periodYear=agi_period.period_year, periodMonth=agi_period.period_month)
  elif current_ym - period_ym > 13:
    op_log.warning(
      "AGI generated for period > 13 months past", companyId=str(company_id), periodYear=agi_period.period_year, periodMonth=agi_period.period_month
    )

  # 6. An existing declaration for the period makes this a correction.
  existing_result = await attempt(
    session,
    "SELECT id, salary_run_id FROM agi_declarations WHERE company_id = :c AND period_year = :y AND period_month = :m",
    {"c": company_id, "y": agi_period.period_year, "m": agi_period.period_month},
  )
  existing = json_row(existing_result.rows[0]) if existing_result.error is None and len(existing_result.rows) == 1 else None

  # Two runs share a redovisningsperiod only when one corrects the other; any other run paid out in the same month
  # would need a merged declaration, which this generator cannot make.
  if existing and existing.get("salary_run_id") and existing["salary_run_id"] not in (run["id"], run.get("corrects_run_id")):
    other = await attempt(
      session,
      "SELECT id, status, period_year, period_month FROM salary_runs WHERE id = CAST(CAST(:id AS text) AS uuid) AND company_id = :c",
      {"id": existing["salary_run_id"], "c": company_id},
    )
    other_run = json_row(other.rows[0]) if other.error is None and len(other.rows) == 1 else None
    if other_run and other_run["status"] != "corrected":
      return _failure(
        "AGI_PERIOD_CONFLICT",
        {
          "period": format_agi_period_dashed(agi_period),
          "other_salary_run_id": other_run["id"],
          "other_run_period": f"{other_run['period_year']}-{int(other_run['period_month']):02d}",
        },
      )

  is_correction = existing is not None

  # 7. The XML.
  try:
    xml = generate_agi_xml(company_data, employee_data, totals, is_correction)
  except AGIIncompleteDataError as err:
    return _failure("AGI_INCOMPLETE_DATA", {"missing_fields": err.missing_fields, "message": str(err)})
  except AGIPayloadTooLargeError as err:
    return _failure("AGI_PAYLOAD_TOO_LARGE", {"message": str(err), "size_bytes": err.size_bytes, "limit_bytes": err.limit_bytes}, 413)
  individuppgifter = build_individuppgifter_snapshot(employee_data)

  # 8. Upsert agi_declarations: the declared whole-krona totals exactly as serialised (FK497/FK487).
  values = {
    "xml_content": xml,
    "individuppgifter": individuppgifter,
    "total_gross": run["total_gross"],
    "total_tax": totals["totalTax"],
    "total_avgifter_basis": totals["totalAvgifterBasis"],
    "total_avgifter": totals["totalAvgifterAmount"],
    "employee_count": len(employee_data),
  }

  async def update_existing(declaration_id: str) -> Any:
    return await update_returning(
      session,
      "agi_declarations",
      {**values, "is_correction": True, "salary_run_id": run["id"]},
      {"id": declaration_id, "company_id": company_id},
      returning="id",
    )

  if existing:
    updated = await update_existing(existing["id"])
    if updated.error is not None:
      return _failure("DATABASE_ERROR", database_error_fields(updated.error))
    agi_declaration_id = existing["id"]
  else:
    inserted = await insert_returning(
      session,
      "agi_declarations",
      {
        "company_id": str(company_id),
        "user_id": str(user_id),
        "salary_run_id": run["id"],
        "period_year": agi_period.period_year,
        "period_month": agi_period.period_month,
        **values,
      },
      returning="id",
    )
    if inserted.error is not None:
      # Two concurrent generations both found no row; the second insert hits the unique constraint and becomes a
      # correction of the first.
      if sqlstate(inserted.error) != "23505":
        return _failure("DATABASE_ERROR", database_error_fields(inserted.error))
      refetch = await attempt(
        session,
        "SELECT id FROM agi_declarations WHERE company_id = :c AND period_year = :y AND period_month = :m",
        {"c": company_id, "y": agi_period.period_year, "m": agi_period.period_month},
      )
      if refetch.error is not None or len(refetch.rows) != 1:
        return _failure("DATABASE_ERROR", database_error_fields(refetch.error or inserted.error))
      now_existing = str(refetch.rows[0]["id"])
      raced = await update_existing(now_existing)
      if raced.error is not None:
        return _failure("DATABASE_ERROR", database_error_fields(raced.error))
      agi_declaration_id = now_existing
      op_log.warning(
        "agi_declarations insert raced; recovered via update", companyId=str(company_id), periodYear=agi_period.period_year, periodMonth=agi_period.period_month
      )
    elif len(inserted.rows) != 1:
      return _failure("DATABASE_ERROR")
    else:
      agi_declaration_id = str(inserted.rows[0]["id"])

  # 9. Stamp the generation time.
  await update_returning(session, "salary_runs", {"agi_generated_at": _iso_now()}, {"id": salary_run_id, "company_id": company_id}, returning="id")

  # 10. agi.generated, best-effort.
  try:
    await event_bus.emit(
      event(
        AgiGenerated(
          agi_id=agi_declaration_id,
          period_year=agi_period.period_year,
          period_month=agi_period.period_month,
          user_id=str(user_id),
          company_id=str(company_id),
        )
      ),
      session=session,
    )
  except Exception as err:
    op_log.warning("agi.generated emit failed", error=str(err))

  op_log.info(
    "AGI declaration generated",
    requestId=request_id,
    salaryRunId=salary_run_id,
    agiDeclarationId=agi_declaration_id,
    isCorrection=is_correction,
    employeeCount=len(employee_data),
  )
  return AgiDeclarationResult(
    ok=True,
    xml=xml,
    agi_declaration_id=agi_declaration_id,
    period_year=agi_period.period_year,
    period_month=agi_period.period_month,
    employee_count=len(employee_data),
    is_correction=is_correction,
    totals=totals,
    org_number=company_data["orgNumber"],
  )
