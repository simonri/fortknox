"""Bokföringsunderlag for one salary run (Lönesammanställning), port of src/lib/salary/run-underlag.ts and
src/lib/salary/pdf/run-underlag-template.tsx (ported early by salary.api.01).

Per employee the lönejournal figures (reports' toSalaryJournalRow, the same mapping as the lönejournal), and below
them the posted verifikat as booked, with account names. Only booked (and corrected) runs have one.
"""

from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession

from api.common.pdf.number_text import pdf_amount
from api.common.pdf.render import render_pdf
from api.common.swedish_months import swedish_month_name
from api.companies.branding_config import get_branding
from api.companies.context import get_company_display_name
from api.companies.org_number import read_company_org_number
from api.money import round_ore_double, to_double
from api.parties.collation import sv_key
from api.reports import service as reports_service
from api.salary.effective_figures import declared_avgifter_note
from api.salary.posted_run_entries import load_posted_salary_run_entries
from api.salary.rows import attempt, json_row, json_rows

TEMPLATES_DIR = Path(__file__).resolve().parent / "templates"

UNDERLAG_STATUSES = ("booked", "corrected")


def _iso_ms(now: datetime) -> str:
  return now.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%S.") + f"{now.microsecond // 1000:03d}Z"


async def build_salary_run_underlag(session: AsyncSession, company_id: Any, run_id: str, now: datetime | None = None) -> dict[str, Any]:
  """`{"ok": True, "data"}` or `{"ok": False, "code"}` (SALARY_RUN_NOT_FOUND / SALARY_RUN_UNDERLAG_NOT_BOOKED). A
  failed read raises, as the TS threw."""
  loaded = await attempt(session, "SELECT * FROM salary_runs WHERE id = CAST(CAST(:id AS text) AS uuid) AND company_id = :c", {"id": run_id, "c": company_id})
  if loaded.error is not None:
    raise loaded.error
  if not loaded.rows:
    return {"ok": False, "code": "SALARY_RUN_NOT_FOUND"}
  run = json_row(loaded.rows[0])
  if run["status"] not in UNDERLAG_STATUSES:
    return {"ok": False, "code": "SALARY_RUN_UNDERLAG_NOT_BOOKED"}

  company_result = await attempt(session, "SELECT name FROM companies WHERE id = :c", {"c": company_id})
  if company_result.error is not None:
    raise company_result.error
  company = json_row(company_result.rows[0]) if company_result.rows else None
  org_number = await read_company_org_number(session, company_id)
  # The employer name follows the current company name, as on the payslip.
  display_name = await get_company_display_name(session, company_id)

  employees_result = await attempt(
    session,
    """
      SELECT to_jsonb(sre) || jsonb_build_object('employee', (SELECT jsonb_build_object('first_name', e.first_name, 'last_name', e.last_name,
             'personnummer_last4', e.personnummer_last4, 'employment_type', e.employment_type,
             'personnel_category', e.personnel_category, 'f_skatt_status', e.f_skatt_status) FROM employees e WHERE e.id = sre.employee_id)) AS row
      FROM salary_run_employees sre
      WHERE sre.company_id = :c AND sre.salary_run_id = CAST(CAST(:id AS text) AS uuid)
      ORDER BY sre.id
    """,
    {"c": company_id, "id": run_id},
  )
  if employees_result.error is not None:
    raise employees_result.error
  employees = [r["row"] for r in json_rows(employees_result)]
  journal_rows = [reports_service.to_salary_journal_row(sre, run) for sre in employees]
  key = await sv_key((r["employeeName"] for r in journal_rows), session)
  journal_rows.sort(key=lambda r: key(r["employeeName"]))

  posted = await load_posted_salary_run_entries(session, company_id, run)
  posted_entries = [e for e in (posted["salaryEntry"], posted["avgifterEntry"], posted["vacationEntry"], posted["pensionEntry"]) if e is not None]

  account_numbers = list(dict.fromkeys(line["account_number"] for e in posted_entries for line in e["lines"]))
  account_names: dict[str, str] = {}
  if account_numbers:
    accounts = await attempt(
      session,
      "SELECT account_number, account_name FROM chart_of_accounts WHERE company_id = :c AND account_number = ANY(CAST(:n AS text[]))",
      {"c": company_id, "n": account_numbers},
    )
    if accounts.error is not None:
      raise accounts.error
    for a in accounts.rows:
      account_names[a["account_number"]] = a["account_name"]

  entries = []
  for entry in posted_entries:
    lines = [
      {
        "account_number": li["account_number"],
        "account_name": account_names.get(li["account_number"]),
        "line_description": li["line_description"],
        "debit_amount": to_double(li["debit_amount"]) if li["debit_amount"] is not None else 0.0,
        "credit_amount": to_double(li["credit_amount"]) if li["credit_amount"] is not None else 0.0,
      }
      for li in entry["lines"]
    ]
    debit = 0.0
    credit = 0.0
    for li in lines:
      debit += li["debit_amount"]
      credit += li["credit_amount"]
    entries.append(
      {
        "description": entry["description"],
        "voucher": entry["voucher"],
        "lines": lines,
        "totalDebit": round_ore_double(debit),
        "totalCredit": round_ore_double(credit),
      }
    )

  avgifter_note = declared_avgifter_note(employees, run["calculation_params"])
  return {
    "ok": True,
    "data": {
      "companyName": display_name if display_name is not None else (company or {}).get("name") or "",
      "companyOrgNumber": org_number or "",
      "periodYear": run["period_year"],
      "periodMonth": run["period_month"],
      "paymentDate": run["payment_date"],
      "isCorrection": run.get("is_correction") is True,
      "corrected": run["status"] == "corrected",
      "generatedAt": _iso_ms(now or datetime.now(UTC)),
      "rows": journal_rows,
      "totals": reports_service.salary_journal_totals(journal_rows),
      # Whole kronor: the arbetsgivaravgifter the run's AGI declares, printed under the öre-exact total. None when the
      # two agree.
      "declaredAvgifter": avgifter_note.declared if avgifter_note is not None else None,
      "entries": entries,
    },
  }


def salary_run_underlag_file_name(data: dict[str, Any]) -> str:
  """ "lonesammanstallning_2026-08.pdf", or "_rattelse" for a correction run."""
  return f"lonesammanstallning_{data['periodYear']}-{int(data['periodMonth']):02d}{'_rattelse' if data['isCorrection'] else ''}.pdf"


def _blank_or_amount(amount: float) -> str:
  """Debit/credit cells stay blank for a zero, as on a printed verifikat."""
  return "" if amount == 0 else pdf_amount(amount)


AMOUNT_KEYS = ("grossSalary", "taxWithheld", "netSalary", "avgifterAmount", "vacationAccrual", "vacationAccrualAvgifter", "totalEmployerCost")


def run_underlag_pdf_context(data: dict[str, Any]) -> dict[str, Any]:
  """What the template prints, each amount already formatted as the react-pdf document formatted it."""
  return {
    "title": "Lönesammanställning",
    "data": data,
    "period_label": f"{swedish_month_name(int(data['periodMonth']))} {data['periodYear']}",
    "generated_date": data["generatedAt"][:10],
    "vouchers": [e["voucher"] for e in data["entries"] if e["voucher"]],
    "rows": [{**r, "amounts": [pdf_amount(r[k]) for k in AMOUNT_KEYS]} for r in data["rows"]],
    "totals": [pdf_amount(data["totals"][k]) for k in AMOUNT_KEYS],
    # AGI amounts are whole kronor and Skatteverket computes the avgift on whole-krona underlag with öretal dropped, so
    # the declared amount sits under the öre-exact total it differs from (crm#1149).
    "declared_avgifter": pdf_amount(data["declaredAvgifter"]) if data["declaredAvgifter"] is not None else None,
    "entries": [
      {
        **e,
        "lines": [{**li, "debit_text": _blank_or_amount(li["debit_amount"]), "credit_text": _blank_or_amount(li["credit_amount"])} for li in e["lines"]],
        "debit_text": pdf_amount(e["totalDebit"]),
        "credit_text": pdf_amount(e["totalCredit"]),
      }
      for e in data["entries"]
    ],
    "app_name": get_branding().app_name.lower(),
  }


async def render_run_underlag_pdf(data: dict[str, Any]) -> bytes:
  return await render_pdf("salary/run_underlag.html", run_underlag_pdf_context(data), [TEMPLATES_DIR])
