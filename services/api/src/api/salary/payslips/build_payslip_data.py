"""Shared PayslipData assembly (port of src/lib/salary/payslips/build-payslip-data.ts, ported early by salary.api.01).

The per-employee PDF route, the token surface and the send build the payslip here, so override coalescing,
breakdown steps and masking cannot drift. The employer's own view always carries every section; the employee copy
follows the company's switches until the run is issued, then the sections fixed on the run (BFL 7 kap. 1 §).

Amounts are the doubles the TS held (numeric columns through to_double); the template formats them.
"""

from typing import Any

from api.money import to_double
from api.salary.deviation_period import has_custom_deviation_window, run_deviation_window
from api.salary.effective_figures import effective_row
from api.salary.personnummer import decrypt_personnummer, mask_personnummer
from api.salary.text_rows import is_text_row, payslip_line_order
from api.salary.vaxa_stod import VAXA_STOD_REFUND_STEP_LABEL

EMPLOYMENT_LABELS = {"employee": "Anställd", "company_owner": "Företagsledare", "board_member": "Styrelseledamot"}


def _num(value: Any) -> Any:
  return to_double(value) if value is not None and not isinstance(value, bool) else value


def parse_payslip_audience_param(value: str | None) -> str | None:
  """`?audience=`: absent, '' or 'employer' is the employer view, 'employee' the handed-out copy, anything else None."""
  if value is None or value == "" or value == "employer":
    return "employer"
  if value == "employee":
    return "employee"
  return None


def parse_payslip_preview_param(value: str | None) -> bool | None:
  """`?preview=`: the employer looking at the employee copy before handing it out, which never issues the run. Absent
  is no preview; anything but the listed values is None, so the route can refuse it."""
  if value is None or value in ("", "0", "false"):
    return False
  if value in ("1", "true"):
    return True
  return None


def issued_payslip_sections(run: dict[str, Any] | None) -> dict[str, bool] | None:
  """The sections fixed on a run when its payslips were issued, or None before that."""
  if not run or not run.get("payslip_sections_issued_at"):
    return None
  employer_cost = run.get("payslip_show_employer_cost")
  employer_cost = True if employer_cost is None else employer_cost
  breakdown = run.get("payslip_show_breakdown")
  return {"employerCost": employer_cost, "breakdown": employer_cost and (True if breakdown is None else breakdown)}


def payslip_sections_for(audience: dict[str, Any], run: dict[str, Any] | None = None) -> dict[str, bool]:
  """Which optional sections a copy prints. Hiding the employer cost also hides the breakdown (its steps carry the
  employer cost figures)."""
  if audience["kind"] == "employer":
    return {"employerCost": True, "breakdown": True}
  issued = issued_payslip_sections(run)
  if issued:
    return issued
  settings = audience.get("settings") or {}
  employer_cost = settings.get("salary_payslip_show_employer_cost")
  employer_cost = True if employer_cost is None else employer_cost
  breakdown = settings.get("salary_payslip_show_breakdown")
  return {"employerCost": employer_cost, "breakdown": employer_cost and (True if breakdown is None else breakdown)}


def payslip_tax_reference(sre: dict[str, Any], emp: dict[str, Any]) -> str:
  """The tax table line: the table and column the run was calculated with (the run row's snapshot), the employee's
  only when the run never had one. No table means Schablon 30%; the column falls back to 1 as the engine does."""
  run_table = sre.get("tax_table_number")
  run_column = sre.get("tax_column")
  run_year = sre.get("tax_table_year")
  has_snapshot = run_table is not None or run_column is not None or run_year is not None
  table = run_table if has_snapshot else emp.get("tax_table_number")
  column = run_column if has_snapshot else emp.get("tax_column")
  if not table:
    return "Schablon 30%"
  return f"Tabell {table}, kol {column or 1}"


def build_payslip_data(
  *, run: dict[str, Any], sre: dict[str, Any], employee: dict[str, Any], company: dict[str, Any], audience: dict[str, Any]
) -> dict[str, Any]:
  emp = employee
  sections = payslip_sections_for(audience, run)

  items = sorted(sre.get("line_items") or [], key=payslip_line_order)
  line_items = [
    {"description": li.get("description"), "amount": 0, "text": True}
    if is_text_row(li)
    else {
      # A line taxed at a flat engångsskatt says so: the breakdown's "Engångsskatt (x %)" step explains the total.
      "description": f"{li['description']} (engångsskatt {_js_number(li['one_off_tax_percent'])} %)"
      if li.get("one_off_tax_percent") is not None
      else li.get("description"),
      "quantity": _num(li.get("quantity")),
      "unitPrice": _num(li.get("unit_price")),
      "amount": _num(li.get("amount")),
    }
    for li in items
  ]

  tax_reference = payslip_tax_reference(sre, emp)

  # Engine steps stay; manual override rows are appended so the breakdown matches the totals. The växa-stöd refund
  # note is the employer's instruction and is left out.
  breakdown = sre.get("calculation_breakdown") or None
  base_steps = [s for s in ((breakdown or {}).get("steps") or []) if s.get("label") != VAXA_STOD_REFUND_STEP_LABEL]
  override_steps: list[dict[str, Any]] = []
  reason = sre.get("override_reason") or "manuell justering"
  # The figures the booking, the AGI and the bank file use: the employee sees what was booked and declared.
  effective = effective_row({**sre, "employee": {"f_skatt_status": emp.get("f_skatt_status")}})
  for column, label, applies in (
    ("tax_withheld_override", "Manuell justering: Skatteavdrag", effective.tax_overridden),
    ("avgifter_basis_override", "Manuell justering: Avgiftsunderlag", sre.get("avgifter_basis_override") is not None),
    ("avgifter_amount_override", "Manuell justering: Arbetsgivaravgifter", effective.avgifter_overridden),
  ):
    if applies:
      override_steps.append({"label": label, "formula": reason, "output": to_double(sre[column])})
  breakdown_steps = [*base_steps, *override_steps] if sections["breakdown"] and (base_steps or override_steps) else None

  bank_account = None
  if emp.get("clearing_number") and emp.get("bank_account_number"):
    bank_account = f"{emp['clearing_number']}-****{emp['bank_account_number'][-4:]}"

  window = run_deviation_window(run)
  return {
    "companyName": company["name"],
    "companyOrgNumber": company.get("org_number") or "",
    "employeeName": f"{emp['first_name']} {emp['last_name']}",
    "personnummerMasked": mask_personnummer(decrypt_personnummer(emp["personnummer"])),
    "employmentType": EMPLOYMENT_LABELS.get(emp.get("employment_type") or "", emp.get("employment_type")),
    "periodYear": run["period_year"],
    "periodMonth": run["period_month"],
    "paymentDate": run["payment_date"],
    # Only printed when the deductions come from another month than the salary.
    "deviationPeriodLabel": f"{window.start} - {window.end}" if has_custom_deviation_window(run) else None,
    "lineItems": line_items,
    "grossSalary": effective.gross_salary,
    "taxWithheld": effective.tax_withheld,
    # The requested förhöjt skatteavdrag frozen on the row at calculation; 0 under an override.
    "extraTaxWithheld": effective.extra_tax_withheld,
    "netSalary": effective.net_salary,
    "taxReference": tax_reference,
    "employerCost": {
      "avgifterRate": _num(sre.get("avgifter_rate")),
      "avgifterAmount": effective.avgifter_amount,
      "vacationAccrual": effective.vacation_accrual,
      "vacationAccrualAvgifter": to_double(sre.get("vacation_accrual_avgifter") or 0),
      "totalEmployerCost": effective.employer_cost,
    }
    if sections["employerCost"]
    else None,
    "ytdGross": _num(sre.get("ytd_gross")),
    "ytdTax": _num(sre.get("ytd_tax")),
    "ytdNet": _num(sre.get("ytd_net")),
    "bankAccount": bank_account,
    "breakdownSteps": breakdown_steps,
  }


def _js_number(value: Any) -> str:
  from api.common.js_error import js_str

  return js_str(_num(value))


def payslip_file_name(run: dict[str, Any], emp: dict[str, Any]) -> str:
  return f"lonespec_{emp['last_name']}_{emp['first_name']}_{run['period_year']}-{int(run['period_month']):02d}.pdf"
