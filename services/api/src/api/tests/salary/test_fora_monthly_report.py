"""Port of src/lib/salary/fora/__tests__/monthly-report.test.ts (7 cases): which runs count for the payment month, the
pay per worker over them, and the warnings, on real rows. The TS asserted the queries' filters; here runs outside the
month, another company's rows and the corrected run are rows that must not reach the report."""

from typing import Any

import httpx
import pytest
from api.salary.fora.monthly_report import generate_fora_monthly_report
from api.tests.salary.conftest import rename_table
from api.tests.salary.payroll_fixtures import PayrollDb, Row, draft_run, employee, line, payroll_db, roster_row
from sqlalchemy import text

__all__ = ["payroll_db"]

pytestmark = pytest.mark.asyncio

KALLE = "195408012230"


def worker(emp_id: str = "emp-1", **overrides: Any) -> Row:
  fields = {
    "first_name": "Kalle",
    "last_name": "Hall",
    "personnummer": KALLE,
    "personnel_category": "arbetare",
    "employment_start": "2020-03-01",
    "fora_fok_id": "FOK306834",
    "fora_fok_start_date": "2024-01-01",
  }
  return employee(emp_id, **{**fields, **overrides})


def uncoded(emp_id: str, **overrides: Any) -> Row:
  return worker(emp_id, fora_fok_id=None, fora_fok_start_date=None, **overrides)


async def org_numbers(db: PayrollDb, company: str | None, settings: str | None) -> None:
  await db.session.execute(text("UPDATE companies SET org_number = :o WHERE id = :c"), {"o": company, "c": db.company_id})
  await db.session.execute(text("UPDATE company_settings SET org_number = :o WHERE company_id = :c"), {"o": settings, "c": db.company_id})


async def generate(db: PayrollDb, tables: dict[str, list[Row]], *, settings_org_number: str | None = None) -> dict[str, Any]:
  await db.seed(tables)
  await org_numbers(db, "556560-1712", settings_org_number)
  return db.named(await generate_fora_monthly_report(db.session, company_id=db.company_id, year=2026, month=10))


async def generated(db: PayrollDb, tables: dict[str, list[Row]], **options: Any) -> dict[str, Any]:
  result = await generate(db, tables, **options)
  assert result["ok"], result
  return result["data"]


async def test_reads_the_payment_month_and_sums_every_counted_run_in_it_less_what_fora_leaves_out(payroll_db: PayrollDb) -> None:
  emp = worker()
  september = roster_row("run-sep", emp, gross_salary=4800)
  october = roster_row("run-oct", emp, gross_salary=31730.4)
  report = await generated(
    payroll_db,
    {
      "employees": [emp],
      "salary_runs": [
        draft_run("run-sep", 2026, 9, "2026-10-01", status="booked"),
        # Replaced by its correction, so it is not read.
        draft_run("run-old", 2026, 10, "2026-10-31", status="corrected"),
        draft_run("run-oct", 2026, 10, "2026-10-31", status="approved", is_correction=True, corrects_run_id="run-old"),
        draft_run("run-aug", 2026, 8, "2026-09-30", status="booked"),
        draft_run("run-nov", 2026, 11, "2026-11-01", status="booked"),
      ],
      "salary_run_employees": [september, october, *(roster_row(run, emp, gross_salary=99999) for run in ("run-old", "run-aug", "run-nov"))],
      "salary_line_items": [
        line(september["id"], "li-1", "hourly_salary", "Timlön", 4800),
        line(october["id"], "li-2", "monthly_salary", "Grundlön", 31250),
        line(october["id"], "li-3", "traktamente_taxable", "Traktamente", 480.4),
      ],
    },
  )
  assert report["salary_run_ids"] == ["run-sep", "run-oct"]
  assert (report["year"], report["month"], report["filename"]) == (2026, 10, "Fora_5565601712_202610.json")
  assert report["file"]["reports"][0]["payrolls"] == [{"employeeId": KALLE, "firstName": "Kalle", "lastName": "Hall", "payMonth": "202610", "payAmount": 36050}]
  assert report["payrolls"] == [
    {
      "employee_id": "emp-1",
      "employee_name": "Kalle Hall",
      "personnummer_masked": "19540801-XXXX",
      "fok_id": "FOK306834",
      "pay_amount": 36050,
      "employment_end": None,
    }
  ]
  assert report["total_pay_amount"] == 36050
  assert report["warnings"] == []


async def test_the_route_answers_the_summary_and_the_file_from_the_books(client: httpx.AsyncClient, payroll_db: PayrollDb) -> None:
  """The port's own: test_fora_route.py mocks the report, so this is the one case through both."""
  await generated(payroll_db, {"employees": [worker(first_name="Åke")]})
  summary = (await client.get("/salary/fora?year=2026&month=10")).json()["data"]
  assert (summary["employee_count"], summary["total_pay_amount"], summary["payrolls"][0]["personnummer_masked"]) == (1, 0, "19540801-XXXX")
  download = await client.get("/salary/fora?year=2026&month=10&download=1")
  assert "Fora_5565601712_202610.json" in download.headers["content-disposition"]
  assert '"firstName": "Åke"' in download.text
  assert download.json()["reports"][0]["payrolls"][0]["payAmount"] == 0


async def test_leaves_out_a_run_that_is_not_approved_yet_and_warns(payroll_db: PayrollDb) -> None:
  emp = worker()
  report = await generated(
    payroll_db,
    {
      "employees": [emp],
      "salary_runs": [draft_run("run-draft", 2026, 10, "2026-10-25", status="review")],
      "salary_run_employees": [roster_row("run-draft", emp, gross_salary=30000)],
    },
  )
  # Still employed: reported with 0, Fora wants every coded worker every month.
  assert [p["pay_amount"] for p in report["payrolls"]] == [0]
  assert report["salary_run_ids"] == []
  assert report["warnings"] == [
    {
      "code": "FORA_RUN_NOT_APPROVED",
      "salary_run_id": "run-draft",
      "run_period": "2026-10",
      "payment_date": "2026-10-25",
      "message": "Lönekörningen för 2026-10 med utbetalning 2026-10-25 är inte godkänd och är inte med i filen.",
    }
  ]


async def test_names_a_paid_arbetare_without_a_code_and_not_a_paid_tjansteman(payroll_db: PayrollDb) -> None:
  coded, arbetare = worker(), uncoded("emp-2", first_name="Bo")
  tjansteman = uncoded("emp-3", first_name="Cia", personnel_category="tjansteman")
  report = await generated(
    payroll_db,
    {
      "employees": [coded, arbetare, tjansteman, uncoded("emp-unpaid")],
      "salary_runs": [draft_run("run-oct", 2026, 10, "2026-10-25", status="booked")],
      "salary_run_employees": [roster_row("run-oct", emp, gross_salary=gross) for emp, gross in ((coded, 30000), (arbetare, 28000), (tjansteman, 45000))],
    },
  )
  assert [p["employee_id"] for p in report["payrolls"]] == ["emp-1"]
  assert [(w["code"], w["employee_id"], w["employee_name"]) for w in report["warnings"]] == [("FORA_ARBETARE_WITHOUT_CODE", "emp-2", "Bo Hall")]


async def test_does_not_report_a_deactivated_worker_again_once_nothing_is_paid(payroll_db: PayrollDb) -> None:
  report = await generated(payroll_db, {"employees": [worker(), worker("emp-2", personnummer="199812172386", is_active=False)]})
  assert [p["employee_id"] for p in report["payrolls"]] == ["emp-1"]


async def test_prefers_the_current_organisation_number_from_company_settings(payroll_db: PayrollDb) -> None:
  report = await generated(payroll_db, {"employees": [worker()]}, settings_org_number="559000-0001")
  assert report["file"]["reports"][0]["organizationNumber"] == "5590000001"
  assert report["filename"] == "Fora_5590000001_202610.json"


async def test_answers_fora_report_incomplete_with_the_issues_when_nobody_has_a_code(payroll_db: PayrollDb) -> None:
  result = await generate(payroll_db, {"employees": [uncoded("emp-1")]})
  assert (result["ok"], result["code"]) == (False, "FORA_REPORT_INCOMPLETE")
  assert [issue["code"] for issue in result["issues"]] == ["FORA_NO_CODED_EMPLOYEES"]


async def test_answers_company_not_found_and_db_error(payroll_db: PayrollDb) -> None:
  gone = await generate_fora_monthly_report(payroll_db.session, company_id="00000000-0000-4000-8000-000000000000", year=2026, month=10)
  assert gone == {"ok": False, "code": "COMPANY_NOT_FOUND"}
  await rename_table(payroll_db.session, "salary_runs")
  failed = await generate_fora_monthly_report(payroll_db.session, company_id=payroll_db.company_id, year=2026, month=10)
  assert (failed["ok"], failed["code"]) == (False, "DB_ERROR")
  assert "salary_runs" in str(failed["cause"])
