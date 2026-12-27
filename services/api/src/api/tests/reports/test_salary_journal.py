"""Port of src/lib/reports/__tests__/salary-journal.test.ts."""

from typing import Any

import pytest
from api.reports.salary_journal import generate_salary_journal, to_salary_journal_row
from api.tests.reports.conftest import AddSalary, Books

RUN = {"period_year": 2026, "period_month": 9, "payment_date": "2026-09-25", "status": "booked"}
EMPLOYEE = {"first_name": "Test", "last_name": "Testsson", "personnummer_last4": "0000", "employment_type": "employee", "f_skatt_status": "a_skatt"}
FIGURES = {
  "gross_salary": 30000,
  "tax_withheld": 7000,
  "net_salary": 23000,
  "avgifter_amount": 9426,
  "vacation_accrual": 3600,
  "vacation_accrual_avgifter": 1131.12,
}


def row(run: dict[str, Any] = RUN, employee: dict[str, Any] | None = None, **stated: Any) -> dict[str, Any]:
  sre = {
    "employee_id": "emp-1",
    **FIGURES,
    "tax_withheld_override": None,
    "avgifter_amount_override": None,
    "avgifter_rate": 0.3142,
    **dict.fromkeys(("sick_days", "vab_days", "parental_days", "vacation_days_taken"), 0),
    "employee": {**EMPLOYEE, **(employee or {})},
  }
  return to_salary_journal_row({**sre, **stated}, run)


def figures(made: dict[str, Any]) -> tuple[Any, ...]:
  return tuple(made[key] for key in ("grossSalary", "taxWithheld", "netSalary", "avgifterAmount", "totalEmployerCost"))


class TestARow:
  def test_carries_the_calculated_figures_when_nothing_is_overridden(self) -> None:
    assert figures(row()) == (30000, 7000, 23000, 9426, 44157.12)

  def test_carries_the_effective_figures_under_review_step_overrides(self) -> None:
    assert figures(row(tax_withheld_override=9000, avgifter_amount_override=8000)) == (30000, 9000, 21000, 8000, 42731.12)

  def test_ignores_an_avgifter_override_on_an_f_skatt_row(self) -> None:
    stated = {"tax_withheld": 0, "net_salary": 30000, "avgifter_amount": 0, "vacation_accrual": 0, "vacation_accrual_avgifter": 0}
    assert figures(row(employee={"f_skatt_status": "f_skatt"}, avgifter_amount_override=5000, **stated)) == (30000, 0, 30000, 0, 30000)


class TestThePersonnelCategory:
  def test_is_the_bookings_stamp_on_a_booked_run(self) -> None:
    assert row(personnel_category="tjansteman", employee={"personnel_category": "arbetare"})["personnelCategory"] == "tjansteman"

  def test_is_the_employees_own_on_an_unbooked_run_as_its_booking_will_be(self) -> None:
    made = row({**RUN, "status": "approved"}, personnel_category="tjansteman", employee={"personnel_category": "arbetare"})
    assert made["personnelCategory"] == "arbetare"

  @pytest.mark.parametrize(("employment_type", "category"), [("company_owner", "arbetare"), ("board_member", "tjansteman")])
  def test_is_left_out_for_owners_and_board_members(self, employment_type: str, category: str) -> None:
    made = row(personnel_category=category, employee={"employment_type": employment_type, "personnel_category": category})
    assert made["personnelCategory"] is None


@pytest.mark.asyncio
class TestTheJournal:
  async def test_totals_the_effective_figures(self, books: Books, add_salary: AddSalary) -> None:
    await add_salary("Test Testsson", 30000, **{**FIGURES, "tax_withheld_override": 9000, "override_reason": "Jämkning"})
    await add_salary("Test Andersson", 30000, **FIGURES)
    # The F-skatt rule reaches the read: this override counts for nothing.
    fskatt = {"tax_withheld": 0, "net_salary": 0, "avgifter_amount": 0, "avgifter_amount_override": 5000, "override_reason": "Jämkning"}
    await add_salary("Test Fsson", 0, employee={"f_skatt_status": "f_skatt"}, **fskatt)
    report = await generate_salary_journal(books.session, books.company_id, 2026)
    assert len(report["rows"]) == 3
    totals = report["totals"]
    assert (totals["taxWithheld"], totals["netSalary"], totals["avgifterAmount"]) == (16000, 44000, 2 * 9426)

  async def test_totals_per_group_only_the_groups_with_rows(self, books: Books, add_salary: AddSalary) -> None:
    await add_salary("Arb Ett", 30000, personnel_category="arbetare")
    await add_salary("Arb Två", 20000, personnel_category="arbetare")
    await add_salary("Tj Ett", 30000, personnel_category="tjansteman")
    await add_salary("Own Ett", 30000, personnel_category="arbetare", employee={"employment_type": "company_owner"})
    report = await generate_salary_journal(books.session, books.company_id, 2026)
    assert [(g["group"], g["employeeCount"], g["grossSalary"]) for g in report["groupTotals"]] == [
      ("arbetare", 2, 50000),
      ("tjansteman", 1, 30000),
      ("company_owner", 1, 30000),
    ]
    assert sum(g["grossSalary"] for g in report["groupTotals"]) == report["totals"]["grossSalary"]
