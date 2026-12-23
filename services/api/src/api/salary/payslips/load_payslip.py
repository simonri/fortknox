"""The one payslip render path (port of src/lib/salary/payslips/load-payslip.ts, ported early by salary.delta.01): what
the dashboard PDF route, the v1 PDF route, the public token PDF route and the token page all load and print.

The door decides only who reads (auth or token) and whether the reader may issue the run's sections; loading, the
audience and the PDF are here. The dashboard PDF route and the token page still load their own rows until their own
delta chunks move them here.
"""

from dataclasses import dataclass
from typing import Any, Literal

from sqlalchemy.ext.asyncio import AsyncSession

from api.companies.org_number import effective_org_number
from api.salary.payslips.build_payslip_data import build_payslip_data, payslip_file_name
from api.salary.payslips.section_snapshot import issue_payslip_sections
from api.salary.rows import attempt, json_row, sqlstate


@dataclass(frozen=True, slots=True)
class LoadedPayslip:
  """`company`: the employer as printed, company_settings.company_name, else the onboarding name. `settings`: the
  employee-copy switches, None without a settings row (column defaults). `settings_error`: a failed settings read, on
  which the employee copy must not fall back to the defaults."""

  run: dict[str, Any]
  sre: dict[str, Any]
  employee: dict[str, Any]
  company: dict[str, Any]
  settings: dict[str, Any] | None
  settings_error: Any


@dataclass(frozen=True, slots=True)
class PayslipLoadFailure:
  reason: Literal["run_not_found", "employee_not_found", "company_not_found", "db_error"]
  error: Any = None


_SRE = """
  SELECT to_jsonb(sre) || jsonb_build_object(
    'employee', (SELECT jsonb_build_object('first_name', e.first_name, 'last_name', e.last_name, 'personnummer', e.personnummer,
                 'employment_type', e.employment_type, 'tax_table_number', e.tax_table_number, 'tax_column', e.tax_column,
                 'clearing_number', e.clearing_number, 'bank_account_number', e.bank_account_number, 'f_skatt_status', e.f_skatt_status)
                 FROM employees e WHERE e.id = sre.employee_id),
    'line_items', coalesce((SELECT jsonb_agg(to_jsonb(li) ORDER BY li.ctid) FROM salary_line_items li
                            WHERE li.salary_run_employee_id = sre.id), '[]'::jsonb)
  ) AS row
  FROM salary_run_employees sre
  WHERE sre.salary_run_id = CAST(CAST(:r AS text) AS uuid) AND sre.employee_id = CAST(CAST(:e AS text) AS uuid) AND sre.company_id::text = :c
"""


async def load_payslip(session: AsyncSession, *, company_id: Any, salary_run_id: str, employee_id: str) -> LoadedPayslip | PayslipLoadFailure:
  c = str(company_id)
  run_result = await attempt(
    session, "SELECT * FROM salary_runs WHERE id = CAST(CAST(:id AS text) AS uuid) AND company_id::text = :c", {"id": str(salary_run_id), "c": c}
  )
  sre_result = await attempt(session, _SRE, {"r": str(salary_run_id), "e": str(employee_id), "c": c})
  company_result = await attempt(session, "SELECT name, org_number FROM companies WHERE id::text = :c", {"c": c})
  settings_result = await attempt(
    session,
    "SELECT company_name, org_number, salary_payslip_show_employer_cost, salary_payslip_show_breakdown FROM company_settings WHERE company_id::text = :c",
    {"c": c},
  )
  # A malformed id (22P02) reads as not found, like a missing row.
  for result in (run_result, sre_result, company_result):
    if result.error is not None and sqlstate(result.error) != "22P02":
      return PayslipLoadFailure("db_error", result.error)
  if not run_result.rows:
    return PayslipLoadFailure("run_not_found")
  if not sre_result.rows:
    return PayslipLoadFailure("employee_not_found")
  if not company_result.rows:
    return PayslipLoadFailure("company_not_found")

  sre = sre_result.rows[0]["row"]
  company = company_result.rows[0]
  settings = dict(settings_result.rows[0]) if settings_result.rows else None
  return LoadedPayslip(
    run=json_row(run_result.rows[0]),
    sre=sre,
    employee=sre["employee"],
    # Truthiness, so an empty company_name falls through to the onboarding name (get_company_display_name's rule).
    company={
      "name": (settings or {}).get("company_name") or company["name"],
      "org_number": effective_org_number((settings or {}).get("org_number"), company["org_number"]),
    },
    settings=settings,
    settings_error=settings_result.error,
  )


@dataclass(frozen=True, slots=True)
class PreparedPayslip:
  data: dict[str, Any]
  file_name: str


@dataclass(frozen=True, slots=True)
class SectionsUnavailable:
  error: Any


async def prepare_payslip(
  session: AsyncSession, payslip: LoadedPayslip, *, company_id: Any, audience: Literal["employer", "employee"], may_issue: bool
) -> PreparedPayslip | SectionsUnavailable:
  """The payslip for one reader. The employer view prints every section. The employee copy follows the company's
  switches, fail closed: a failed settings read refuses rather than print sections hidden from employees. `may_issue` (a
  member or key that may write the run, or the employee's own link) hands the copy out: the first employee copy of an
  approved run fixes its sections on the run, and every later copy prints those. Without it nothing is written."""
  reader: dict[str, Any] = {"kind": "employer"}
  run = payslip.run
  if audience == "employee":
    if payslip.settings_error is not None:
      return SectionsUnavailable(payslip.settings_error)
    reader = {"kind": "employee", "settings": payslip.settings}
    if may_issue:
      issued = await issue_payslip_sections(session, company_id=company_id, run=payslip.run, settings=payslip.settings)
      if not issued.ok:
        return SectionsUnavailable(issued.error)
      run = {**payslip.run, **issued.snapshot}
  data = build_payslip_data(run=run, sre=payslip.sre, employee=payslip.employee, company=payslip.company, audience=reader)
  return PreparedPayslip(data=data, file_name=payslip_file_name(payslip.run, payslip.employee))
