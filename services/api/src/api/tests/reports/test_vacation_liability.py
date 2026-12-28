"""Ports of src/lib/reports/__tests__/{vacation-liability-opening,vacation-liability-window}.test.ts and
src/app/api/reports/vacation-liability/__tests__/route.test.ts, over the company's rows where the TS queued a mock; with
semesterskuld-pdf.test.ts."""

from datetime import UTC, datetime
from io import BytesIO
from typing import Any
from unittest.mock import AsyncMock
from uuid import uuid4

import httpx
import pytest
import pytest_asyncio
from api.common import dates
from api.reports import vacation_liability, vacation_liability_endpoints
from api.reports.vacation_liability import generate_vacation_liability, vacation_liability_check
from api.salary import semesterberedning
from api.tests.reports.conftest import Books, pdf_text
from openpyxl import load_workbook
from sqlalchemy import text

pytestmark = pytest.mark.asyncio

REPORT = "/reports/vacation-liability"


class Payroll:
  """Anna, on procentregeln with 25 days, whose payslips name their accrual. Nothing gives her a day value: the computed liability is
  zero."""

  def __init__(self, books: Books, employee_id: str) -> None:
    self.books, self.employee_id = books, employee_id

  async def slip(self, payment_date: str, accrual: float, days: float = 0, avgifter: float | None = None, **columns: Any) -> None:
    run = await self.books.insert(
      "salary_runs", period_year=int(payment_date[:4]), period_month=int(payment_date[5:7]), payment_date=payment_date, status="booked"
    )
    await self.books.insert(
      "salary_run_employees",
      **{
        "salary_run_id": run,
        "employee_id": self.employee_id,
        "employment_degree": 100,
        "monthly_salary": 0,
        "salary_type": "monthly",
        "vacation_accrual": accrual,
        "vacation_accrual_avgifter": round(accrual * 0.3142, 2) if avgifter is None else avgifter,
        "avgifter_rate": 0.3142,
        "vacation_days_taken": days,
        **columns,
      },
    )

  async def opening(self, cutover: str = "2026-07-01", remaining: float = 12.5, saved: dict[str, float] | None = None, **columns: Any) -> None:
    amounts = {"opening_semester_liability": 42000, "opening_semester_liability_avgifter": 13196.4}
    await self.books.insert(
      "employee_opening_balances",
      **{
        "employee_id": self.employee_id,
        "cutover_date": cutover,
        "vacation_paid_days_remaining": remaining,
        "vacation_saved_days_by_year": saved or {},
        **amounts,
        **columns,
      },
    )

  async def ledger(self, entitled: float, taken: float, saved: dict[str, float], saved_taken: dict[str, float] | None = None) -> None:
    await self.books.insert(
      "employee_vacation_balances",
      employee_id=self.employee_id,
      vacation_year_start="2026-01-01",
      entitled_days=entitled,
      taken_days=taken,
      saved_days=saved,
      saved_days_taken=saved_taken or {},
    )

  async def closure(self, year_start: str, liability: float, rate: float = 0.3142, **columns: Any) -> None:
    row = {"employee_id": self.employee_id, "computed_liability_sek": liability, "avgifter_rate": rate}
    await self.books.insert("vacation_year_closures", vacation_year_start=year_start, report={"rows": [row]}, **columns)

  async def report(self, as_of: str = "2026-12-31") -> dict[str, Any]:
    return await generate_vacation_liability(self.books.session, self.books.company_id, as_of)

  async def row(self, as_of: str = "2026-12-31") -> dict[str, Any]:
    [row] = (await self.report(as_of))["rows"]
    return row


@pytest_asyncio.fixture
async def anna(books: Books) -> Payroll:
  await books.settings(salary_vacation_year_basis="calendar")
  employee = await books.insert(
    "employees",
    first_name="Anna",
    last_name="Andersson",
    personnummer="x",
    personnummer_last4="0000",
    employment_start="2015-01-01",
    vacation_rule="procentregeln",
    vacation_days_per_year=25,
    vacation_days_saved=0,
    salary_type="monthly",
    monthly_salary=0,
  )
  return Payroll(books, employee)


class TestOpeningBalances:
  async def test_adds_opening_sek_terms_and_starts_days_from_the_imported_balance(self, anna: Payroll) -> None:
    await anna.slip("2026-07-25", 4200, 3)
    await anna.opening(saved={"2025": 5, "2024": 2})
    report = await anna.report()
    [row] = report["rows"]
    assert (row["accruedAmount"], row["accruedAvgifter"], row["totalLiability"]) == (46200, 14516.04, 60716.04)
    assert (row["vacationDaysRemaining"], row["vacationDaysSaved"]) == (9.5, 7)
    assert report["totals"]["totalLiability"] == 60716.04

  async def test_ignores_opening_rows_for_report_years_before_the_cutover_year(self, anna: Payroll) -> None:
    await anna.opening()
    row = await anna.row("2025-12-31")
    assert (row["accruedAmount"], row["vacationDaysRemaining"]) == (0, 25)

  async def test_is_a_no_op_for_companies_without_opening_rows(self, anna: Payroll) -> None:
    await anna.slip("2026-07-25", 4200)
    row = await anna.row()
    assert (row["accruedAmount"], row["vacationDaysRemaining"], row["vacationDaysSaved"]) == (4200, 25, 0)

  async def test_prefers_the_vacation_ledger_for_days_when_a_row_exists(self, anna: Payroll) -> None:
    await anna.slip("2026-07-25", 4200, 3)
    await anna.ledger(12.5, 4, {"2025": 5, "2024": 2})
    await anna.opening(saved={"2025": 5})
    row = await anna.row()
    assert [row[f"vacationDays{part}"] for part in ("Entitled", "Taken", "Remaining", "Saved")] == [12.5, 4, 8.5, 7]
    assert row["accruedAmount"] == 46200

  async def test_shows_the_forskottsskuld_as_its_own_row_and_subtracts_it_from_the_net_liability(self, anna: Payroll) -> None:
    await anna.slip("2026-07-25", 4200, 3)
    await anna.opening(opening_advance_vacation_debt=4500)
    report = await anna.report()
    [row] = report["rows"]
    expected = {"accruedAmount": 46200, "accruedAvgifter": 14516.04, "advanceVacationDebt": 4500, "totalLiability": 60716.04, "netLiability": 56216.04}
    assert {key: row[key] for key in expected} == expected
    assert {key: report["totals"][key] for key in expected} == expected

  async def test_carries_the_forskottsskuld_into_later_report_years_and_drops_it_before_cutover(self, anna: Payroll) -> None:
    await anna.opening(opening_advance_vacation_debt=4500)
    assert (await anna.row("2027-12-31"))["advanceVacationDebt"] == 4500
    assert (await anna.row("2025-12-31"))["advanceVacationDebt"] == 0

  async def test_counts_sparade_dagar_net_of_saved_category_consumption_from_the_ledger(self, anna: Payroll) -> None:
    await anna.ledger(25, 5, {"2025": 5, "2024": 2}, {"2024": 2, "2025": 1})
    assert (await anna.row())["vacationDaysSaved"] == 4


class TestTheSekWindow:
  async def test_before_any_close_keeps_every_booked_accrual_not_only_this_calendar_year(self, anna: Payroll) -> None:
    await anna.slip("2025-11-25", 4000, 2)
    await anna.slip("2026-02-25", 4200, 3)
    await anna.slip("2027-01-25", 999)
    await anna.opening("2025-01-01", 20)
    report = await anna.report()
    [row] = report["rows"]
    assert (row["accruedAmount"], report["closedYear"]) == (50200, None)
    # Without a ledger row the days count the current vacation year's runs only.
    assert row["vacationDaysTaken"] == 3

  async def test_after_a_close_starts_from_the_closed_liability_and_drops_the_cutover_opening(self, anna: Payroll) -> None:
    await anna.closure("2025-01-01", 10000)
    await anna.slip("2025-12-31", 9999)
    await anna.slip("2026-01-25", 4200)
    await anna.opening("2025-01-01", 20)
    report = await anna.report()
    [row] = report["rows"]
    assert report["closedYear"] == {"start": "2025-01-01", "end": "2025-12-31"}
    assert (row["accruedAmount"], row["accruedAvgifter"]) == (14200, 4461.64)

  async def test_as_of_the_closed_year_end_equals_the_trued_up_liability(self, anna: Payroll) -> None:
    await anna.closure("2025-01-01", 10000, rate=0.1021)
    row = await anna.row("2025-12-31")
    assert (row["accruedAmount"], row["accruedAvgifter"]) == (10000, 1021)

  async def test_ignores_a_closure_whose_year_ends_after_the_date(self, anna: Payroll) -> None:
    await anna.closure("2026-01-01", 99999)
    await anna.closure("2025-01-01", 10000)
    await anna.slip("2026-03-25", 4200)
    report = await anna.report("2026-06-30")
    assert (report["closedYear"]["end"], report["rows"][0]["accruedAmount"]) == ("2025-12-31", 14200)

  async def test_follows_the_april_to_march_basis_for_the_close_boundary_and_the_day_columns(self, anna: Payroll) -> None:
    await anna.books.settings(salary_vacation_year_basis="statutory_apr_mar")
    await anna.closure("2025-04-01", 10000)
    await anna.slip("2026-03-31", 9999)
    await anna.slip("2026-04-25", 4200)
    report = await anna.report()
    assert (report["vacationYearStart"], report["closedYear"]) == ("2026-04-01", {"start": "2025-04-01", "end": "2026-03-31"})
    assert report["rows"][0]["accruedAmount"] == 14200

  @pytest.mark.parametrize(("closed_at", "expected"), [("2026-01-10T00:00:00+00:00", 12000), ("2026-01-20T00:00:00+00:00", 10000)])
  async def test_of_a_close_and_a_remeasurement_on_its_year_end_the_later_one_stands(self, anna: Payroll, closed_at: str, expected: float) -> None:
    await anna.closure("2025-01-01", 10000, closed_at=closed_at)
    measured = {"employee_id": anna.employee_id, "computed_liability_sek": 12000, "computed_avgifter_sek": 3770.4}
    entry = await anna.books.verifikat("2025-12-31")
    await anna.books.insert(
      "vacation_liability_remeasurements",
      as_of_date="2025-12-31",
      kind="standalone",
      journal_entry_id=entry,
      report={"rows": [measured]},
      created_at="2026-01-15T00:00:00+00:00",
    )
    report = await anna.report()
    assert (report["rows"][0]["accruedAmount"], report["remeasuredAt"]) == (expected, "2025-12-31" if expected == 12000 else None)

  async def test_refuses_a_malformed_as_of_date(self, anna: Payroll) -> None:
    for bad in ("2026", "2026-13-45", "", "undefined"):
      with pytest.raises(ValueError, match="Invalid as-of date"):
        await anna.report(bad)

  async def test_surfaces_a_failed_closure_read_instead_of_reporting_without_the_anchor(self, anna: Payroll) -> None:
    await anna.books.session.execute(text("ALTER TABLE vacation_year_closures RENAME TO away"))
    with pytest.raises(Exception, match="vacation_year_closures"):
      await anna.report()

  async def test_the_check_reports_booked_minus_report_per_account(self, anna: Payroll) -> None:
    await anna.slip("2026-01-25", 4200)
    report = await anna.report()
    assert vacation_liability_check(report, {"booked2920": 4200, "booked2940": 1319.64}) == {
      "booked2920": 4200,
      "booked2940": 1319.64,
      "difference2920": 0,
      "difference2940": 0,
      # Nothing prices her days: computed 0.
      "computedDifference2920": -4200,
      "computedDifference2940": -1319.64,
      "computedDifferenceTotal": -5519.64,
    }
    off = vacation_liability_check(report, {"booked2920": 5000.1, "booked2940": 1000})
    assert (off["difference2920"], off["difference2940"]) == (800.1, -319.64)


class TestShortWeek:
  """Semesterlagen 12 a §."""

  async def test_counts_days_off_in_paid_days_and_shows_the_remaining_days_off(self, anna: Payroll) -> None:
    await anna.books.session.execute(text("UPDATE employees SET workdays_per_week = 4"))
    await anna.slip("2026-06-25", 3000, 8, vacation_paid_days_per_day_off=1.25)
    row = await anna.row()
    assert [row[f"vacationDays{part}"] for part in ("Taken", "Remaining", "OffRemaining")] == [10, 15, 12]

  async def test_has_no_separate_days_off_figure_on_a_five_day_week(self, anna: Payroll) -> None:
    await anna.slip("2026-06-25", 3000, 8)
    row = await anna.row()
    assert (row["vacationDaysTaken"], row["vacationDaysOffRemaining"]) == (8, None)


@pytest.fixture
def reports(monkeypatch: pytest.MonkeyPatch) -> AsyncMock:
  read = AsyncMock(wraps=vacation_liability.generate_vacation_liability)
  monkeypatch.setattr(vacation_liability, "generate_vacation_liability", read)
  return read


def at(monkeypatch: pytest.MonkeyPatch, now: datetime) -> None:
  monkeypatch.setattr(vacation_liability_endpoints, "today_iso_stockholm", lambda: dates.today_iso_stockholm(now))
  monkeypatch.setattr(vacation_liability_endpoints, "stockholm_year_month", lambda: dates.stockholm_year_month(now))


@pytest_asyncio.fixture
async def priced(anna: Payroll) -> Payroll:
  """30 000 a month on sammalöneregeln, 4 200 accrued in March, 5 000 and 1 319.64 booked on 2920 and 2940."""
  await anna.books.session.execute(text("UPDATE employees SET vacation_rule = 'sammaloneregeln', monthly_salary = 30000, employment_degree = 100"))
  await anna.slip("2026-03-25", 4200, 5)
  await anna.books.verifikat("2026-03-25", ("7290", 5000, 0), ("7519", 1319.64, 0), ("2920", 0, 5000), ("2940", 0, 1319.64))
  await anna.books.session.execute(text("UPDATE companies SET name = 'Testbolaget AB', org_number = '5560000001'"))
  return anna


class TestRoute:
  async def test_returns_401_when_not_authenticated(self, anonymous: httpx.AsyncClient, reports: AsyncMock) -> None:
    assert (await anonymous.get(REPORT, params={"year": "2026"})).status_code == 401
    reports.assert_not_awaited()

  async def test_returns_400_on_a_malformed_period_id_or_format(self, client: httpx.AsyncClient, books: Books, reports: AsyncMock) -> None:
    assert (await client.get(REPORT, params={"period_id": "nope"})).status_code == 400
    assert (await client.get(REPORT, params={"year": "2026", "format": "docx"})).status_code == 400
    reports.assert_not_awaited()

  async def test_returns_404_when_the_period_does_not_belong_to_the_company(self, client: httpx.AsyncClient, books: Books, reports: AsyncMock) -> None:
    assert (await client.get(REPORT, params={"period_id": str(uuid4())})).status_code == 404
    reports.assert_not_awaited()

  async def test_reports_as_of_the_period_end_with_the_booked_check(
    self, client: httpx.AsyncClient, priced: Payroll, reports: AsyncMock, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    # The year has ended: a running one is valued as of today.
    for now, as_of in ((datetime(2027, 2, 1, tzinfo=UTC), "2026-12-31"), (datetime(2026, 6, 15, tzinfo=UTC), "2026-06-15")):
      at(monkeypatch, now)
      res = await client.get(REPORT, params={"period_id": str(priced.books.period_id)})
      assert (res.status_code, res.headers["Cache-Control"]) == (200, "private, no-store")
      assert reports.await_args is not None and reports.await_args.args[2] == as_of
      data = res.json()["data"]
      assert data["asOfDate"] == as_of
      totals, check = data["totals"], data["check"]
      assert totals["computedLiability"] > 0
      assert (check["booked2920"], check["booked2940"], check["difference2920"], check["difference2940"]) == (5000, 1319.64, 800, 0)
      assert check["computedDifference2920"] == pytest.approx(totals["computedLiability"] - 5000)
      assert check["computedDifferenceTotal"] == pytest.approx(totals["computedTotal"] - 6319.64)

  async def test_takes_the_swedish_year_when_no_date_is_given_also_on_new_years_night(
    self, client: httpx.AsyncClient, books: Books, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    at(monkeypatch, datetime(2026, 12, 31, 23, 30, tzinfo=UTC))
    assert (await client.get(REPORT)).json()["data"]["asOfDate"] == "2027-12-31"

  async def test_keeps_the_legacy_year_parameter_as_december_31(self, client: httpx.AsyncClient, books: Books) -> None:
    assert (await client.get(REPORT, params={"year": "2025"})).json()["data"]["asOfDate"] == "2025-12-31"
    assert (await client.get(REPORT, params={"year": "2025", "as_of": "2026-05-31"})).json()["data"]["asOfDate"] == "2026-05-31"

  async def test_drops_the_check_not_the_report_when_no_period_covers_the_date_or_it_cannot_be_read(
    self, client: httpx.AsyncClient, anna: Payroll, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    res = await client.get(REPORT, params={"year": "2031"})
    assert (res.status_code, res.json()["data"]["check"], len(res.json()["data"]["rows"])) == (200, None, 1)
    monkeypatch.setattr(semesterberedning, "booked_vacation_balances", AsyncMock(side_effect=RuntimeError("boom")))
    res = await client.get(REPORT, params={"year": "2026"})
    assert (res.status_code, res.json()["data"]["check"], len(res.json()["data"]["rows"])) == (200, None, 1)

  async def test_downloads_a_pdf(self, client: httpx.AsyncClient, priced: Payroll, ledger_leases: list[str]) -> None:
    await priced.opening("2025-01-01", 20, opening_advance_vacation_debt=1500)
    data = (await client.get(REPORT, params={"year": "2026"})).json()["data"]
    assert ledger_leases == []
    res = await client.get(REPORT, params={"year": "2026", "format": "pdf"})
    assert (res.status_code, res.headers["Content-Type"]) == (200, "application/pdf")
    assert "semesterskuld-testbolaget-ab-20261231.pdf" in res.headers["Content-Disposition"]
    printed = pdf_text(res)
    for expected in ("Testbolaget AB", "Org.nr: 556000-0001", "Anna Andersson", "Avstämning mot bokföringen", "Skillnad att bokföra", "5 000,00", "1 319,64"):
      assert expected in printed, expected
    assert f"{data['totals']['computedTotal']:,.2f}".replace(",", " ").replace(".", ",") in printed
    assert "Förskottsskuld (fordran på anställda, ingår inte i 2920 och 2940): 1 500,00" in printed
    assert len(ledger_leases) == 1
    # Of a repeated format the lease reads the first, the answer the last, as in Accounted.
    assert (await client.get(f"{REPORT}?year=2026&format=json&format=pdf")).content.startswith(b"%PDF-")
    assert len(ledger_leases) == 1

  async def test_downloads_an_empty_pdf_without_a_check(self, client: httpx.AsyncClient, books: Books) -> None:
    printed = pdf_text(await client.get(REPORT, params={"year": "2031", "format": "pdf"}))
    assert "Inga anställda med semesterskuld." in printed
    assert "Avstämning" not in printed

  async def test_downloads_an_xlsx(self, client: httpx.AsyncClient, priced: Payroll) -> None:
    res = await client.get(REPORT, params={"year": "2026", "format": "xlsx"})
    assert res.status_code == 200
    assert res.headers["Content-Type"] == "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
    assert "semesterskuld-testbolaget-ab-20261231.xlsx" in res.headers["Content-Disposition"]
    header, row = load_workbook(BytesIO(res.content)).worksheets[0].iter_rows(values_only=True)
    [reported] = (await client.get(REPORT, params={"year": "2026"})).json()["data"]["rows"]
    printed = dict(zip(header, row, strict=True))
    assert (printed["Anställd"], printed["Uttagna dagar"], printed["Semesterlön (2920)"], printed["Summa skuld"]) == ("Anna Andersson", 5, 4200, 5519.64)
    assert printed["Beräknad skuld"] == pytest.approx(reported["computedLiability"] + reported["computedAvgifter"])

  async def test_answers_500_without_leaking_the_database_message(self, client: httpx.AsyncClient, books: Books, monkeypatch: pytest.MonkeyPatch) -> None:
    broken = AsyncMock(side_effect=RuntimeError('relation "vacation_year_closures" does not exist'))
    monkeypatch.setattr(vacation_liability, "generate_vacation_liability", broken)
    res = await client.get(REPORT, params={"year": "2026"})
    assert res.status_code == 500
    assert "relation" not in res.text
