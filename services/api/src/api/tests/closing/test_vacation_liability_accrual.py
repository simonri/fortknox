"""src/lib/bokslut/accruals/__tests__/accrual-detector.test.ts: the vacation-liability proposal is anchored on the
current 2920 balance, and is never a "zero it" card for a company whose payroll lives elsewhere."""

from collections.abc import Callable
from decimal import Decimal
from inspect import getsource
from typing import Any
from uuid import UUID, uuid4

import pytest
import pytest_asyncio
from api.closing.accruals.accrual_detector import assess_vacation_liability
from api.closing.accruals.types import AccrualProposal
from api.closing.service import build_accruals_proposal, propose_vacation_liability_change
from api.models.user import User
from api.reports import service as reports
from api.salary.vacation_ledger import compute_entitled_days
from api.salary.vacation_liability_valuation import compute_vacation_liability
from api.tests.bookkeeping.conftest import insert_period
from api.tests.bookkeeping.journal_fixtures import replace
from api.tests.salary.conftest import company
from api.tests.salary.payroll_fixtures import PayrollDb, Row, payroll_db
from api.tests.salary.test_vacation_liability_valuation import seed, slips, staff
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

__all__ = ["company", "payroll_db"]

pytestmark = pytest.mark.asyncio

COMPANY = uuid4()
CLOSING = "2026-12-31"


def digits(value: str) -> str:
  return "".join(ch for ch in value if ch.isdigit())


def employee(**over: Any) -> dict[str, Any]:
  return {
    "employeeId": "e-1",
    "employeeName": "Anna Andersson",
    "employmentStart": "2020-01-01",
    "vacationRule": "procentregeln",
    "vacationDaysEntitled": 25,
    "liabilityDays": 25,
    "dayValue": 2400,
    "dayValueEstimated": False,
    "earningPay": 0,
    "variablePay": 0,
    "accruedAmount": 0,
    "computedLiability": 60000,
    "liabilityChangeAccount": "7290",
    **over,
  }


type Books = Callable[..., None]


@pytest.fixture
def books(monkeypatch: pytest.MonkeyPatch) -> Books:
  """The two reports the proposal reads: the vacation report's rows, and what 2920 holds (nothing booked when None)."""

  def given(rows: list[dict[str, Any]], *, credit: int | None = None, debit: int = 0, booked: int | None = None) -> None:
    computed = sum(row["computedLiability"] for row in rows)
    replace(
      monkeypatch,
      reports,
      "generate_vacation_liability",
      returns={
        "rows": rows,
        "totals": {"accruedAmount": computed if booked is None else booked, "computedLiability": computed},
        "vacationYearStart": "2026-01-01",
      },
    )
    on_2920 = [] if credit is None else [{"account_number": "2920", "closing_credit": Decimal(credit), "closing_debit": Decimal(debit)}]
    replace(monkeypatch, reports, "generate_trial_balance", returns={"rows": on_2920})

  return given


def staffed(count: int, total: int) -> list[dict[str, Any]]:
  return [employee(employeeId=f"e-{i}", computedLiability=Decimal(total) / count) for i in range(count)]


async def propose(session: AsyncSession, **options: Any) -> AccrualProposal:
  proposal, notice = await assess_vacation_liability(session, COMPANY, "p1", closing_date=CLOSING, **options)
  assert notice is None
  assert proposal is not None
  return proposal


def legs(proposal: AccrualProposal) -> list[tuple[str, Decimal, Decimal]]:
  return [(line["account_number"], line["debit_amount"], line["credit_amount"]) for line in proposal["lines"]]


class TestAssessVacationLiability:
  async def test_declines_with_a_notice_when_2920_carries_a_balance_but_no_employees_exist(self, session: AsyncSession, books: Books) -> None:
    books([], credit=1361046)
    proposal, notice = await assess_vacation_liability(session, COMPANY, "p1", closing_date=CLOSING)
    assert proposal is None
    nbsp = chr(0x00A0)
    assert notice == (
      f"Semesterlöneskuld 1{nbsp}361{nbsp}046 kr på 2920 men inga anställda finns i Fortknox; lön körs troligen i ett annat system. "
      + "Ingen justering föreslås; stäm av skulden mot lönesystemet."
    )

  async def test_also_declines_on_a_debit_balance_naming_the_absolute_amount(self, session: AsyncSession, books: Books) -> None:
    books([], credit=0, debit=2500)
    proposal, notice = await assess_vacation_liability(session, COMPANY, "p1", closing_date=CLOSING)
    assert proposal is None
    assert notice is not None
    assert "2500" in digits(notice)

  async def test_stays_silent_without_employees_and_balance(self, session: AsyncSession, books: Books) -> None:
    books([])
    assert await assess_vacation_liability(session, COMPANY, "p1", closing_date=CLOSING) == (None, None)

  async def test_proposes_the_delta_when_employees_exist(self, session: AsyncSession, books: Books) -> None:
    books(staffed(4, 100000), credit=80000)
    proposal = await propose(session)
    assert proposal["kind"] == "vacation_liability_change"
    assert proposal["computation"].items() >= {"current_2920": 80000, "closing_target": 100000, "delta": 20000, "employee_rows": 4}.items()
    assert ("2920", 0, 20000) in legs(proposal)
    assert proposal["label"] == "Ökning av semesterlöneskuld (20000 kr + avgifter)"
    # Carried forward, never reversed.
    assert proposal["reverses_on"] is None

  async def test_targets_the_computed_liability_not_the_booked_specification(self, session: AsyncSession, books: Books) -> None:
    books(staffed(2, 100000), credit=80000, booked=80000)
    computation = (await propose(session))["computation"]
    assert (computation["current_2920"], computation["closing_target"], computation["delta"]) == (80000, 100000, 20000)

  async def test_splits_the_change_over_7090_and_7290_by_each_employees_share(self, session: AsyncSession, books: Books) -> None:
    books(
      [employee(employeeId="e-arb", computedLiability=75000, liabilityChangeAccount="7090"), employee(employeeId="e-tj", computedLiability=25000)],
      credit=80000,
    )
    proposal = await propose(session)
    assert legs(proposal) == [("7090", 15000, 0), ("7290", 5000, 0), ("2920", 0, 20000), ("7519", 6284, 0), ("2940", 0, 6284)]
    assert "7090/7290" in proposal["description"]

  async def test_proposes_a_decrease_when_the_liability_fell(self, session: AsyncSession, books: Books) -> None:
    books(staffed(2, 50000), credit=80000)
    proposal = await propose(session)
    assert (proposal["computation"]["delta"], proposal["computation"]["employee_rows"]) == (-30000, 2)
    assert legs(proposal) == [("7290", 0, 30000), ("2920", 30000, 0), ("7519", 0, 9426), ("2940", 9426, 0)]
    assert proposal["label"] == "Minskning av semesterlöneskuld (30000 kr + avgifter)"

  async def test_refuses_an_invalid_closing_date(self, session: AsyncSession, books: Books) -> None:
    with pytest.raises(ValueError, match="Invalid closing date: x"):
      await assess_vacation_liability(session, COMPANY, "p1", closing_date="x")


UNCHANGED = (26284, [("7290", 20000, 0), ("2920", 0, 20000), ("7519", 6284, 0), ("2940", 0, 6284)])


class TestTheWorkingsBehindTheTarget:
  """A reviewer must be able to trace the target per employee, and see when a figure rests on an estimate or a
  part-year employment."""

  async def assess(self, session: AsyncSession, books: Books, *rows: dict[str, Any], employee_detail: bool = True) -> AccrualProposal:
    books(list(rows), credit=40000)
    proposal = await propose(session, employee_detail=employee_detail)
    assert (proposal["amount"], legs(proposal)) == UNCHANGED
    return proposal

  async def test_returns_each_employees_figures(self, session: AsyncSession, books: Books) -> None:
    proposal = await self.assess(
      session,
      books,
      employee(liabilityDays=20, earningPay=8000, computedLiability=56000),
      employee(
        employeeId="e-2",
        employeeName="Bo Berg",
        employmentStart="2018-03-01",
        vacationRule="sammaloneregeln",
        liabilityDays=4,
        dayValue=900,
        variablePay=400,
        computedLiability=4000,
      ),
    )
    computation = proposal["computation"]
    assert computation.items() >= {"current_2920": 40000, "closing_target": 60000, "delta": 20000, "vacation_year_start": "2026-01-01"}.items()
    assert computation["employees"] == [
      {
        "employee_id": "e-1",
        "employee_name": "Anna Andersson",
        "employment_start": "2020-01-01",
        "vacation_rule": "procentregeln",
        "entitled_days": 25,
        "valued_days": 20,
        "day_value": 2400,
        "day_value_estimated": False,
        "earning_pay": 8000,
        "variable_pay": 0,
        "liability": 56000,
      },
      {
        "employee_id": "e-2",
        "employee_name": "Bo Berg",
        "employment_start": "2018-03-01",
        "vacation_rule": "sammaloneregeln",
        "entitled_days": 25,
        "valued_days": 4,
        "day_value": 900,
        "day_value_estimated": False,
        "earning_pay": 0,
        "variable_pay": 400,
        "liability": 4000,
      },
    ]
    assert proposal["warnings"] == []

  async def test_warns_when_a_day_value_is_estimated_from_todays_pay(self, session: AsyncSession, books: Books) -> None:
    proposal = await self.assess(session, books, employee(dayValueEstimated=True))
    assert proposal["warnings"] == [
      "Dagvärdet är uppskattat från dagens lön för Anna Andersson: lönebesked för intjänandeåret saknas i Fortknox. "
      + "Kontrollera semesterlöneskulden innan du godkänner."
    ]

  async def test_warns_when_an_employment_started_inside_the_intjanandear(self, session: AsyncSession, books: Books) -> None:
    proposal = await self.assess(session, books, employee(employmentStart="2026-09-01"))
    assert proposal["warnings"] == [
      "Anställningen började under intjänandeåret för Anna Andersson (2026-09-01): "
      + "kontrollera antalet semesterdagar och semesterlöneskulden innan du godkänner."
    ]

  async def test_does_not_warn_for_an_employment_that_started_on_the_intjanandears_first_day(self, session: AsyncSession, books: Books) -> None:
    assert (await self.assess(session, books, employee(employmentStart="2026-01-01")))["warnings"] == []

  async def test_leaves_out_the_employees_and_names_nobody_without_employee_detail(self, session: AsyncSession, books: Books) -> None:
    """Names, employment start, day value and pay are payroll data."""
    proposal = await self.assess(
      session,
      books,
      employee(dayValueEstimated=True, employmentStart="2026-09-01", computedLiability=30000),
      employee(employeeId="e-2", employeeName="Bo Berg", dayValueEstimated=True, computedLiability=30000),
      employee_detail=False,
    )
    assert "employees" not in proposal["computation"]
    assert proposal["computation"].items() >= {"current_2920": 40000, "closing_target": 60000, "employee_rows": 2}.items()
    estimated, started = proposal["warnings"]
    assert estimated.startswith("Dagvärdet är uppskattat från dagens lön för 2 anställda:")
    assert started.startswith("Anställningen började under intjänandeåret för 1 anställd:")
    for private in ("Anna Andersson", "Bo Berg", "2026-09-01"):
      assert private not in estimated + started

  async def test_employee_detail_is_off_unless_asked_for(self, session: AsyncSession, books: Books) -> None:
    books([employee()], credit=40000)
    assert "employees" not in (await propose(session))["computation"]


async def vacation_report(session: AsyncSession, company_id: UUID, as_of: str) -> dict[str, Any]:
  """reports' generateVacationLiability over salary's real valuation, until reports ports it."""
  valuation = await compute_vacation_liability(session, company_id, as_of)
  start = valuation["vacation_year_start"]
  staff_rows = (
    await session.execute(text("SELECT id::text, employment_start::text, vacation_days_per_year FROM employees WHERE company_id = :c"), {"c": company_id})
  ).all()
  employments = {row.id: row for row in staff_rows}
  return {
    "rows": [
      {
        "employeeId": row["employee_id"],
        "employeeName": row["employee_name"],
        "employmentStart": employments[row["employee_id"]].employment_start,
        "vacationRule": row["vacation_rule"],
        "vacationDaysEntitled": compute_entitled_days(
          valuation["basis"], start, float(employments[row["employee_id"]].vacation_days_per_year), employments[row["employee_id"]].employment_start
        ),
        "liabilityDays": row["valued_days"],
        "dayValue": row["day_value_sek"],
        "dayValueEstimated": row["vacation_rule"] == "procentregeln" and row["day_value_basis"] == "current_pay",
        "earningPay": row["earning_sek"],
        "variablePay": row["variable_vacation_pay_sek"],
        "computedLiability": row["computed_liability_sek"],
        "liabilityChangeAccount": row["liability_change_account"],
      }
      for row in valuation["rows"]
    ],
    "totals": {"computedLiability": valuation["totals"]["computed_liability"]},
    "vacationYearStart": start,
  }


class TestProcentregelnHiresDuringACalendarIntjanandear:
  """Semesterlagen 7 §, 16 b §: the real valuation; only the trial balance (what 2920 holds) is given."""

  @pytest.fixture(autouse=True)
  def _report(self, monkeypatch: pytest.MonkeyPatch) -> None:
    if "PortStub(" in getsource(reports.generate_vacation_liability):
      monkeypatch.setattr(reports, "generate_vacation_liability", vacation_report)

  def on_2920(self, monkeypatch: pytest.MonkeyPatch, credit: int) -> None:
    replace(
      monkeypatch,
      reports,
      "generate_trial_balance",
      returns={"rows": [{"account_number": "2920", "closing_credit": Decimal(credit), "closing_debit": Decimal(0)}]},
    )

  def hires(self) -> list[Row]:
    terms = {"last_name": "Hire", "vacation_rule": "procentregeln", "monthly_salary": 35000, "employment_start": "2026-06-01"}
    return [staff(emp_id, first_name=emp_id.upper(), **terms) for emp_id in ("e-1", "e-2")]

  async def pay(self, db: PayrollDb, *, without_august_for: str | None = None) -> None:
    """A payslip a month from June to December for each, 35 000 kr of semesterunderlag, paid the 25th."""
    hires = self.hires()
    payslips = [slip for hire in hires for slip in slips(hire, 2026, [m for m in range(6, 13) if not (m == 8 and hire["id"] == without_august_for)])]
    await seed(db, hires, payslips)

  async def test_targets_15_days_each_at_12_percent_of_seven_months_pay(self, payroll_db: PayrollDb, monkeypatch: pytest.MonkeyPatch) -> None:
    self.on_2920(monkeypatch, 50000)
    await self.pay(payroll_db)
    proposal, _ = await assess_vacation_liability(payroll_db.session, payroll_db.company_id, "p1", closing_date=CLOSING, employee_detail=True)
    assert proposal is not None
    computation = proposal["computation"]
    assert (computation["current_2920"], computation["closing_target"], computation["delta"]) == (50000, 58800, 8800)
    assert len(computation["employees"]) == 2
    for row in computation["employees"]:
      expected = {"employment_start": "2026-06-01", "entitled_days": 15, "valued_days": 15, "day_value": 1960, "earning_pay": 0, "liability": 29400}
      assert row.items() >= {**expected, "day_value_estimated": False}.items()
    assert ("2920", 0, 8800) in legs(proposal)
    assert not any("uppskattat" in warning for warning in proposal["warnings"])

  async def test_proposes_nothing_when_2920_holds_what_the_runs_accrued(self, payroll_db: PayrollDb, monkeypatch: pytest.MonkeyPatch) -> None:
    """7 x 4 200 kr each; the flat 25 days proposed +42 000 kr."""
    self.on_2920(monkeypatch, 58800)
    await self.pay(payroll_db)
    assert await assess_vacation_liability(payroll_db.session, payroll_db.company_id, "p1", closing_date=CLOSING) == (None, None)

  async def test_an_employee_whose_payslips_are_missing_gets_todays_pay_flagged(self, payroll_db: PayrollDb, monkeypatch: pytest.MonkeyPatch) -> None:
    self.on_2920(monkeypatch, 50000)
    await self.pay(payroll_db, without_august_for="e-2")
    proposal, _ = await assess_vacation_liability(payroll_db.session, payroll_db.company_id, "p1", closing_date=CLOSING, employee_detail=True)
    assert proposal is not None
    by_name = {row["employee_name"]: row for row in proposal["computation"]["employees"]}
    assert (by_name["E-1 Hire"]["day_value_estimated"], by_name["E-1 Hire"]["liability"]) == (False, 29400)
    # 15 days (not 25) at 35 000 x 12 x 12 % / 25.
    assert (by_name["E-2 Hire"]["day_value_estimated"], by_name["E-2 Hire"]["day_value"], by_name["E-2 Hire"]["liability"]) == (True, 2016, 30240)
    assert proposal["computation"]["closing_target"] == 59640
    assert (
      "Dagvärdet är uppskattat från dagens lön för E-2 Hire: lönebesked för intjänandeåret saknas i Fortknox. "
      + "Kontrollera semesterlöneskulden innan du godkänner."
    ) in proposal["warnings"]


async def test_a_declined_assessment_gives_the_post_route_nothing_to_book(session: AsyncSession, books: Books) -> None:
  books([], credit=1361046)
  assert await propose_vacation_liability_change(session, COMPANY, "p1", closing_date=CLOSING) is None


class TestBuildAccrualsProposal:
  @pytest_asyncio.fixture
  async def period(self, session: AsyncSession, user: User, company: UUID) -> str:
    return str(await insert_period(session, company, user.id, "2026-01-01", CLOSING, name="2026"))

  async def test_carries_the_notice_when_the_detector_declined(self, session: AsyncSession, company: UUID, period: str, books: Books) -> None:
    books([], credit=1361046)
    snapshot = await build_accruals_proposal(session, company, period)
    assert snapshot["fiscalPeriod"] == {"id": period, "name": "2026", "period_start": "2026-01-01", "period_end": CLOSING}
    assert snapshot["proposals"] == []
    [notice] = snapshot["notices"]
    assert "inga anställda" in notice

  async def test_has_no_notices_when_a_proposal_was_made(self, session: AsyncSession, company: UUID, period: str, books: Books) -> None:
    books(staffed(1, 100000), credit=80000)
    snapshot = await build_accruals_proposal(session, company, period)
    assert snapshot["notices"] == []
    [proposal] = snapshot["proposals"]
    assert "employees" not in proposal["computation"]

  async def test_lists_the_employees_when_asked_for_employee_detail(self, session: AsyncSession, company: UUID, period: str, books: Books) -> None:
    books(staffed(1, 100000), credit=80000)
    snapshot = await build_accruals_proposal(session, company, period, employee_detail=True)
    [listed] = snapshot["proposals"][0]["computation"]["employees"]
    assert listed["employee_id"] == "e-0"

  async def test_refuses_a_period_that_is_not_the_companys(self, session: AsyncSession, company: UUID, books: Books) -> None:
    with pytest.raises(ValueError, match="Fiscal period not found"):
      await build_accruals_proposal(session, company, str(uuid4()))
