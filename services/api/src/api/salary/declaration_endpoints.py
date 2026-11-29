"""The salary declaration downloads: the KU10 kontrolluppgift for a year (port of src/app/api/salary/ku/[year]/
route.ts) and the AGI XML for a run (port of src/app/api/salary/runs/[id]/agi/xml/route.ts). Both files are
räkenskapsinformation per BFL 7 kap (7-year retention)."""

import re
from typing import Any

from fastapi.responses import JSONResponse
from starlette.responses import Response

from api.common.error_messages import get_error_message
from api.common.errors import error_response_from_code
from api.common.js_error import UNDEFINED, js_str
from api.common.route_context import RouteContext, with_route_context
from api.common.zod import js_trim
from api.money import js_round2, to_double
from api.salary.agi.generate_declaration import generate_agi_declaration
from api.salary.benefit_payments import resolve_taxable_benefits, stale_benefit_total_refusal
from api.salary.ku10_generator import generate_ku10_xml
from api.salary.router import router
from api.salary.rows import attempt, json_rows


def _parse_int(text: str) -> int | None:
  """parseInt(text): leading whitespace and sign, then the leading digits; NaN (None) without any."""
  m = re.match(r"([+-]?[0-9]+)", js_trim(text))
  return int(m.group(1)) if m else None


def _one(result: Any) -> dict[str, Any] | None:
  """`.single()`'s data: the one row, else null (an error or a row count other than one)."""
  if result.error is not None or len(result.rows) != 1:
    return None
  return dict(result.rows[0])


@router.get("/salary/ku/{year}", summary="KU10 kontrolluppgift XML for a calendar year", response_model=None)
@with_route_context("salary.ku.export")
async def get_ku10(ctx: RouteContext, year: str) -> Response:
  year_num = _parse_int(year)
  if year_num is None or year_num < 2020 or year_num > 2100:
    return JSONResponse({"error": "Ogiltigt år"}, status_code=400)

  company = _one(await attempt(ctx.session, "SELECT name, org_number FROM companies WHERE id = :c", {"c": ctx.company_id}))
  if company is None:
    return JSONResponse({"error": "Företag hittades inte"}, status_code=404)
  settings = _one(
    await attempt(ctx.session, "SELECT company_name, org_number, phone, email FROM company_settings WHERE company_id = :c", {"c": ctx.company_id})
  )
  profile = _one(await attempt(ctx.session, "SELECT full_name, email FROM profiles WHERE id = :u", {"u": ctx.user.id}))

  run_employees = await attempt(
    ctx.session,
    """
      SELECT sre.employee_id, sre.gross_salary, sre.benefit_values, sre.tax_withheld, sre.tax_withheld_override,
             sre.avgifter_basis, sre.avgifter_basis_override,
             (SELECT jsonb_build_object('personnummer', e.personnummer, 'specification_number', e.specification_number,
                     'employment_start', e.employment_start, 'employment_end', e.employment_end)
              FROM employees e WHERE e.id = sre.employee_id) AS employee,
             jsonb_build_object('period_year', r.period_year, 'period_month', r.period_month, 'status', r.status) AS salary_run,
             coalesce((SELECT jsonb_agg(jsonb_build_object('item_type', li.item_type, 'amount', li.amount) ORDER BY li.ctid)
                       FROM salary_line_items li WHERE li.salary_run_employee_id = sre.id), '[]'::jsonb) AS line_items
      FROM salary_run_employees sre
      JOIN salary_runs r ON r.id = sre.salary_run_id
      WHERE sre.company_id = :c
      ORDER BY sre.created_at, sre.ctid
    """,
    {"c": ctx.company_id},
  )
  if run_employees.error is not None:
    return JSONResponse({"error": get_error_message(run_employees.error)}, status_code=500)

  booked_for_year = [sre for sre in json_rows(run_employees) if sre["salary_run"]["period_year"] == year_num and sre["salary_run"]["status"] == "booked"]

  by_employee: dict[str, dict[str, Any]] = {}
  for sre in booked_for_year:
    emp = sre.get("employee")
    if not emp:
      continue
    current = by_employee.get(sre["employee_id"]) or {
      "personnummer": emp["personnummer"],
      "specificationNumber": emp["specification_number"],
      "employmentStart": emp["employment_start"],
      "employmentEnd": emp["employment_end"],
      "totalGross": 0.0,
      "totalTax": 0.0,
      "totalAvgifterBasis": 0.0,
      "benefitCar": 0.0,
      "benefitHousing": 0.0,
      "benefitMeals": 0.0,
      "benefitOther": 0.0,
    }
    current["totalGross"] += to_double(sre["gross_salary"])
    # The advanced-mode override, so the KU matches the AGI and the ledger.
    current["totalTax"] += to_double(sre["tax_withheld_override"] if sre["tax_withheld_override"] is not None else sre["tax_withheld"])
    current["totalAvgifterBasis"] += to_double(sre["avgifter_basis_override"] if sre["avgifter_basis_override"] is not None else sre["avgifter_basis"])

    line_items = sre.get("line_items") or []
    for li in line_items:
      amount = to_double(li["amount"])
      if li["item_type"] == "benefit_car":
        current["benefitCar"] += amount
      elif li["item_type"] == "benefit_housing":
        current["benefitHousing"] += amount
      elif li["item_type"] == "benefit_meals":
        current["benefitMeals"] += amount
      elif li["item_type"] in ("benefit_wellness", "benefit_other"):
        current["benefitOther"] += amount

    # The kontrolluppgift carries the förmånsvärde the payslip was taxed on (after the employee's payment), taken
    # off per payslip before the year is summed.
    resolution = resolve_taxable_benefits(line_items)
    if not resolution.ok:
      return JSONResponse({"error": f"Anställd {emp['specification_number']}: {resolution.error}"}, status_code=422)
    benefits = resolution.benefits
    assert benefits is not None
    run = sre["salary_run"]
    stale = stale_benefit_total_refusal(
      who=f"Anställd {emp['specification_number']}",
      period_year=run["period_year"],
      period_month=run["period_month"],
      document="kontrolluppgiften",
      stored_benefit_values=sre["benefit_values"],
      benefits=benefits,
    )
    if stale:
      return JSONResponse({"error": stale}, status_code=422)

    if benefits.reduction > 0:
      reduced = benefits.reduced_type
      if reduced == "benefit_car":
        current["benefitCar"] -= benefits.reduction
      elif reduced == "benefit_housing":
        current["benefitHousing"] -= benefits.reduction
      elif reduced == "benefit_meals":
        current["benefitMeals"] -= benefits.reduction
      elif reduced in ("benefit_wellness", "benefit_other"):
        current["benefitOther"] -= benefits.reduction
      # benefit_bike is in no KU bucket: nothing to take the reduction from.

    by_employee[sre["employee_id"]] = current

  if not by_employee:
    return JSONResponse({"error": f"Inga bokförda lönekörningar för {year_num}"}, status_code=404)

  # The employer name follows the current company name (company_settings.company_name), not the onboarding one.
  company_name = (settings or {}).get("company_name") or company["name"]
  company_data = {
    "orgNumber": ((settings or {}).get("org_number") or company["org_number"] or "").strip(),
    "companyName": company_name,
    "year": year_num,
    "contactName": ((profile or {}).get("full_name") or company_name or "").strip(),
    "contactPhone": ((settings or {}).get("phone") or "").strip(),
    "contactEmail": ((settings or {}).get("email") or (profile or {}).get("email") or ctx.user.email or "").strip(),
  }
  employee_data = [ku10_employee(emp) for emp in by_employee.values()]

  xml = generate_ku10_xml(company_data, employee_data)
  return Response(
    xml,
    media_type="application/xml; charset=utf-8",
    headers={"Content-Disposition": f'attachment; filename="KU10_{js_str(company["org_number"])}_{year_num}.xml"'},
  )


def ku10_employee(emp: dict[str, Any]) -> dict[str, Any]:
  """One KU10EmployeeData from the year's sums: Math.round(x*100)/100, benefits only when positive."""

  def r(x: float) -> float:
    return float(js_round2(x))

  out: dict[str, Any] = {
    "personnummer": emp["personnummer"],
    "specificationNumber": emp["specificationNumber"],
    "totalGross": r(emp["totalGross"]),
    "totalTax": r(emp["totalTax"]),
    "totalAvgifterBasis": r(emp["totalAvgifterBasis"]),
  }
  for key in ("benefitCar", "benefitHousing", "benefitMeals", "benefitOther"):
    if emp[key] > 0:
      out[key] = r(emp[key])
  if emp["employmentStart"]:
    out["employmentStart"] = emp["employmentStart"]
  if emp["employmentEnd"]:
    out["employmentEnd"] = emp["employmentEnd"]
  return out


@router.get("/salary/runs/{run_id}/agi/xml", summary="AGI arbetsgivardeklaration XML for a salary run", response_model=None)
@with_route_context("salary.run.agi.xml")
async def get_agi_xml(ctx: RouteContext, run_id: str) -> Response:
  """Generates (and stores, correction-aware) the run's arbetsgivardeklaration and answers it as a download. FK570
  stays constant per employee; corrections resubmit with the same number (agi-filing.md)."""
  result = await generate_agi_declaration(
    ctx.session,
    company_id=ctx.company_id,
    user_id=ctx.user.id,
    user_email=ctx.user.email or None,
    salary_run_id=run_id,
    log=ctx.log,
    request_id=ctx.request_id,
  )
  if not result.ok:
    details = UNDEFINED if result.details is None else result.details
    return error_response_from_code(result.code or "INTERNAL_ERROR", ctx.log, request_id=ctx.request_id, details=details, status=result.status)
  # Header-injection defence (OWASP V3.2/V4): the org number is user-editable.
  safe_org = re.sub(r"[^0-9A-Za-z-]", "", result.org_number)
  safe_period = re.sub(r"[^0-9]", "", f"{result.period_year}{result.period_month:02d}")
  return Response(
    result.xml,
    media_type="application/xml; charset=utf-8",
    headers={"Content-Disposition": f'attachment; filename="AGI_{safe_org}_{safe_period}.xml"'},
  )
