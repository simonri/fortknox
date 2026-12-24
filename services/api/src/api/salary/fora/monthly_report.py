"""Fora's monthly report for one company and one payment month (port of src/lib/salary/fora/monthly-report.ts): the file
the employer uploads on Fora's Mina sidor, and the summary the user checks before uploading it. A pure read: nothing is
stored or stamped, because a file sent twice replaces itself at Fora (api.salary.fora.file).

The month is the payment month, as for the AGI (kontantprincipen; Fora: "Lönen ska rapporteras på den månad den har
betalats ut"): every salary run whose payment_date falls in it. Approved, paid and booked runs count. A run a correction
replaced ('corrected') is left out for its correction, which keeps the original payment_date. A draft or a run in review
is not paid yet: it is left out with a warning.
"""

from decimal import Decimal
from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession

from api.common.invariants.org_number import org_number_key
from api.common.js_error import js_trim
from api.companies.org_number import effective_org_number
from api.money import sum_ore
from api.parties.collation import sv_key
from api.salary.deviation_period import month_window
from api.salary.fora.file import ForaEmployeeInput, build_fora_file
from api.salary.fora.pay import fora_pay_amount
from api.salary.personnummer import decrypt_personnummer, mask_personnummer
from api.salary.rows import attempt, json_rows

_COUNTED_STATUSES = ("approved", "paid", "booked")
_UNPAID_STATUSES = ("draft", "review")

_RUNS_SQL = """
  SELECT id, status, period_year, period_month, payment_date FROM salary_runs
   WHERE company_id = :c AND payment_date BETWEEN CAST(CAST(:first AS text) AS date) AND CAST(CAST(:last AS text) AS date)
   ORDER BY payment_date
"""

_ROSTER_SQL = """
  SELECT sre.employee_id, sre.gross_salary,
         COALESCE((SELECT jsonb_agg(jsonb_build_object('item_type', li.item_type, 'amount', li.amount, 'is_taxable', li.is_taxable,
                                                       'is_gross_deduction', li.is_gross_deduction, 'is_net_deduction', li.is_net_deduction)
                                    ORDER BY li.id)
                     FROM salary_line_items li WHERE li.salary_run_employee_id = sre.id), '[]'::jsonb) AS line_items
    FROM salary_run_employees sre
   WHERE sre.company_id = :c AND sre.salary_run_id = ANY(CAST(CAST(:runs AS text[]) AS uuid[]))
   ORDER BY sre.id
"""

# Everyone with a code, plus whoever was paid (to name an arbetare without one).
_EMPLOYEES_SQL = """
  SELECT id, first_name, last_name, personnummer, employment_type, personnel_category, employment_start, employment_end,
         address_line1, postal_code, city, fora_fok_id, fora_fok_start_date, is_active
    FROM employees
   WHERE company_id = :c AND (fora_fok_id IS NOT NULL OR id = ANY(CAST(CAST(:paid AS text[]) AS uuid[])))
   ORDER BY fora_fok_id IS NULL, id
"""


def _not_approved(run: dict[str, Any]) -> dict[str, Any]:
  period = f"{run['period_year']}-{run['period_month']:02d}"
  return {
    "code": "FORA_RUN_NOT_APPROVED",
    "salary_run_id": run["id"],
    "run_period": period,
    "payment_date": run["payment_date"],
    "message": f"Lönekörningen för {period} med utbetalning {run['payment_date']} är inte godkänd och är inte med i filen.",
  }


async def generate_fora_monthly_report(session: AsyncSession, *, company_id: Any, year: int, month: int) -> dict[str, Any]:
  """`{"ok": True, "data"}` with year, month, filename ("Fora_<orgnr>_<YYYYMM>.json"), file, payrolls (whole kronor, as in
  the file), total_pay_amount, salary_run_ids (the runs whose pay is in the file) and warnings; or `{"ok": False, "code"}`:
  FORA_REPORT_INCOMPLETE with `issues`, COMPANY_NOT_FOUND, or DB_ERROR with the driver error under `cause`."""
  window = month_window(year, month)
  company = await attempt(
    session,
    "SELECT c.org_number, s.org_number AS settings_org_number FROM companies c LEFT JOIN company_settings s ON s.company_id = c.id WHERE c.id = :c",
    {"c": company_id},
  )
  if company.error is not None:
    return {"ok": False, "code": "DB_ERROR", "cause": company.error}
  if not company.rows:
    return {"ok": False, "code": "COMPANY_NOT_FOUND"}
  org_number = effective_org_number(company.rows[0]["settings_org_number"], company.rows[0]["org_number"]) or ""

  read_runs = await attempt(session, _RUNS_SQL, {"c": company_id, "first": window.start, "last": window.end})
  if read_runs.error is not None:
    return {"ok": False, "code": "DB_ERROR", "cause": read_runs.error}
  runs = json_rows(read_runs)
  warnings = [_not_approved(run) for run in runs if run["status"] in _UNPAID_STATUSES]
  counted_run_ids = [run["id"] for run in runs if run["status"] in _COUNTED_STATUSES]

  # Fora pay per employee, summed over the month's runs.
  pay_by_employee: dict[str, list[Decimal]] = {}
  if counted_run_ids:
    roster = await attempt(session, _ROSTER_SQL, {"c": company_id, "runs": counted_run_ids})
    if roster.error is not None:
      return {"ok": False, "code": "DB_ERROR", "cause": roster.error}
    for sre in json_rows(roster):
      pay_by_employee.setdefault(sre["employee_id"], []).append(fora_pay_amount(sre["gross_salary"], sre["line_items"]))

  read_employees = await attempt(session, _EMPLOYEES_SQL, {"c": company_id, "paid": list(pay_by_employee)})
  if read_employees.error is not None:
    return {"ok": False, "code": "DB_ERROR", "cause": read_employees.error}
  employees = json_rows(read_employees)

  has_coded_employees = any(e["fora_fok_id"] for e in employees)
  inputs: list[ForaEmployeeInput] = []
  for e in employees:
    amounts = pay_by_employee.get(e["id"])
    pay = sum_ore(amounts) if amounts else None
    if not e["fora_fok_id"] or not e["fora_fok_start_date"]:
      # Only worth saying once the company reports to Fora at all.
      if has_coded_employees and pay is not None and e["employment_type"] == "employee" and e["personnel_category"] == "arbetare":
        name = js_trim(f"{e['first_name']} {e['last_name']}")
        warnings.append(
          {
            "code": "FORA_ARBETARE_WITHOUT_CODE",
            "employee_id": e["id"],
            "employee_name": name,
            "message": f"{name} är arbetare och fick lön i månaden men har ingen Fora-kod, så lönen är inte med i filen. "
            + "Lägg in koden på den anställda om hen ska rapporteras till Fora.",
          }
        )
      continue
    # A deactivated employee with nothing paid this month is not reported again.
    if not e["is_active"] and pay is None:
      continue
    inputs.append(
      ForaEmployeeInput(
        id=e["id"],
        personnummer=decrypt_personnummer(e["personnummer"]),
        first_name=e["first_name"],
        last_name=e["last_name"],
        address_line1=e["address_line1"],
        postal_code=e["postal_code"],
        city=e["city"],
        fok_id=e["fora_fok_id"],
        fok_start_date=e["fora_fok_start_date"],
        employment_start=e["employment_start"],
        employment_end=e["employment_end"],
        pay=pay,
      )
    )

  name_key = await sv_key((name for e in inputs for name in (e.last_name, e.first_name)), session)
  built = build_fora_file(org_number=org_number, year=year, month=month, employees=inputs, name_key=name_key)
  if not built["ok"]:
    return {"ok": False, "code": "FORA_REPORT_INCOMPLETE", "issues": built["issues"]}

  personnummer = {e.id: e.personnummer for e in inputs}
  payrolls = [{**p, "personnummer_masked": mask_personnummer(personnummer[p["employee_id"]])} for p in built["payrolls"]]
  return {
    "ok": True,
    "data": {
      "year": year,
      "month": month,
      "filename": f"Fora_{org_number_key(org_number)}_{year}{month:02d}.json",
      "file": built["file"],
      "payrolls": payrolls,
      "total_pay_amount": sum(p["pay_amount"] for p in payrolls),
      "salary_run_ids": counted_run_ids,
      "warnings": [*warnings, *built["warnings"]],
    },
  }
