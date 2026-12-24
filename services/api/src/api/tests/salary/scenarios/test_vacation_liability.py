"""Area b of the payroll scenario catalogue, semesterlöneskuld valuation (port of Accounted's
src/lib/salary/__tests__/scenarios/vacation-liability.test.ts; vacation_liability_scenarios.py holds the data and the
sources).

The TS ran over Supabase mocks; here the employees, ledger rows, payslips and company settings are real. As in the TS,
the year-close scenarios stub the trial balance (the booked 2920/2940) and the ledger sync, and the true-up and
convention scenarios hand the owed-day count over in place of the valuation's own: how the engine counts days on a date
is the subject of the year-close scenarios and the valuation's tests.
"""

import json
from collections.abc import Sequence
from dataclasses import fields
from datetime import date
from typing import Any
from uuid import UUID

import pytest
from api.models.user import User
from api.money import round_ore_double, to_double
from api.reports import service as reports
from api.salary import calculation_engine, semesterberedning, vacation_liability_valuation
from api.salary.semesterberedning import day_value_sek, preview_vacation_year_close
from api.salary.vacation_liability_days import VacationLiabilityDays
from api.salary.vacation_liability_plan import RemeasureLine, build_remeasure_plan
from api.salary.vacation_liability_remeasure import dimension_bag_order
from api.salary.vacation_liability_valuation import VacationLiabilityValuation, compute_vacation_liability
from api.tests.ledger.conftest import insert_period
from api.tests.salary.conftest import insert_employee, insert_row, insert_run, insert_run_employee
from api.tests.salary.scenarios.catalogue import scenario_params
from api.tests.salary.scenarios.harness import PayslipExpected, PayslipInputs, actual_for, run_payslip
from api.tests.salary.scenarios.vacation_liability_scenarios import (
  LIABILITY_SCENARIOS,
  ConventionExpected,
  ConventionInputs,
  DayValueExpected,
  DayValueInputs,
  LiabilityScenario,
  TrueUpExpected,
  TrueUpInputs,
  YearCloseExpected,
  YearCloseInputs,
)
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio

EMPLOYMENT_START = date(2019, 3, 1)


class Books:
  def __init__(self, session: AsyncSession, monkeypatch: pytest.MonkeyPatch, user: User, company: UUID) -> None:
    self.session, self.monkeypatch, self.user, self.company = session, monkeypatch, user, company

  async def settings(self, **policy: str) -> None:
    await self.session.execute(
      text("UPDATE company_settings SET salary_vacation_year_basis = 'calendar', salary_calculation_policy = CAST(:p AS jsonb) WHERE company_id = :c"),
      {"p": json.dumps(policy), "c": self.company},
    )

  async def employee(self, *, birth_year: int, **values: Any) -> UUID:
    return await insert_employee(
      self.session,
      self.company,
      self.user.id,
      personnummer=f"{birth_year}06151234",
      employment_type="employee",
      salary_type="monthly",
      employment_degree=100,
      hours_per_week=40,
      workdays_per_week=5,
      employment_start=EMPLOYMENT_START,
      **{"vacation_days_per_year": 25, **values},
    )

  async def earning_year_payslips(self, employee_id: UUID, year: int, semesterunderlag: float) -> None:
    """Twelve booked runs, one per month, each carrying a twelfth of the semesterunderlag in its "Semesteravsättning
    (procentregeln ...)" step (the calculation_breakdown the run engine stores)."""
    per_month = round_ore_double(semesterunderlag / 12)
    for month in range(1, 13):
      basis = per_month if month < 12 else round_ore_double(semesterunderlag - 11 * per_month)
      run_id = await insert_run(self.session, self.company, self.user.id, period_year=year, period_month=month, status="booked")
      steps = [{"label": "Semesteravsättning (procentregeln 12 %)", "input": {"vacation_basis": basis}}]
      await insert_run_employee(self.session, self.company, run_id, employee_id, calculation_breakdown=json.dumps({"steps": steps}))

  async def close_year(self, inputs: YearCloseInputs) -> dict[str, Any]:
    async def sync(session: AsyncSession, company_id: Any, employee_ids: list[str], as_of: str | None = None) -> dict[str, Any]:
      return {"ok": True}

    async def trial_balance(session: AsyncSession, company_id: Any, fiscal_period_id: str, **_: Any) -> dict[str, Any]:
      return {
        "rows": [
          {"account_number": "2920", "closing_credit": inputs.booked_2920, "closing_debit": 0},
          {"account_number": "2940", "closing_credit": inputs.booked_2940, "closing_debit": 0},
        ],
        "totalDebit": 0,
        "totalCredit": 0,
        "isBalanced": True,
      }

    self.monkeypatch.setattr(semesterberedning, "sync_vacation_ledger_for_employees", sync)
    self.monkeypatch.setattr(reports, "generate_trial_balance", trial_balance)
    year = int(inputs.closing_year_start[:4])
    await self.settings()
    await insert_period(self.session, self.company, self.user.id, start=date(year, 1, 1), end=date(year, 12, 31))
    employee_id = await self.employee(**{f.name: getattr(inputs.employee, f.name) for f in fields(inputs.employee)})
    await insert_row(
      self.session,
      "employee_vacation_balances",
      {
        "company_id": self.company,
        "employee_id": employee_id,
        "vacation_year_start": date(year, 1, 1),
        "entitled_days": inputs.ledger.entitled_days,
        "taken_days": inputs.ledger.taken_days,
        "saved_days": json.dumps(dict(inputs.ledger.saved_days)),
        "accrued_days": 0,
        "forced_payout_days": 0,
        "status": "open",
      },
    )
    if inputs.earning_year_semesterunderlag is not None:
      await self.earning_year_payslips(employee_id, year, inputs.earning_year_semesterunderlag)

    result = await preview_vacation_year_close(self.session, self.company, inputs.closing_year_start)
    assert result["ok"] is True, result
    return result["data"]

  async def valuation(self, as_of_date: str, policy: str, days: Sequence[float]) -> VacationLiabilityValuation:
    """compute_vacation_liability with the given owed days per employee, in roster order."""
    queue = list(days)

    def forced(**_: Any) -> VacationLiabilityDays:
      owed = queue.pop(0)
      return {"current_year_days": owed, "saved_days": 0, "earning_days": 0, "unclosed_year_days": 0, "total_days": owed}

    self.monkeypatch.setattr(vacation_liability_valuation, "vacation_liability_days", forced)
    await self.settings(vacation_day_value=policy)
    valuation = await compute_vacation_liability(self.session, self.company, as_of_date)
    assert queue == [], "every forced day count was consumed"
    return valuation


@pytest.fixture
def books(session: AsyncSession, monkeypatch: pytest.MonkeyPatch, user: User, company: UUID) -> Books:
  return Books(session, monkeypatch, user, company)


def net(lines: Sequence[RemeasureLine], account: str) -> float:
  """Sum of a verifikat's lines on one account, debit positive."""
  return round_ore_double(sum(to_double(li["debit_amount"] - li["credit_amount"]) for li in lines if li["account_number"] == account))


async def run_true_up(books: Books, inputs: TrueUpInputs, expected: TrueUpExpected) -> None:
  for n, e in enumerate(inputs.employees):
    await books.employee(
      birth_year=e.birth_year,
      last_name=f"Employee {n}",
      vacation_rule=e.vacation_rule,
      monthly_salary=e.monthly_salary,
      semestertillagg_rate=e.semestertillagg_rate,
    )
  valuation = await books.valuation(inputs.as_of_date, "daily_divisor", [e.remaining_days for e in inputs.employees])
  # The booked specification: one employee holds the whole booked balance (several: the plan spreads the rest over the
  # computed liabilities).
  rows = valuation["rows"]
  plan = build_remeasure_plan(
    valuation,
    [
      {
        "employee_id": rows[0]["employee_id"],
        "employee_name": rows[0]["employee_name"],
        "accrued_amount": inputs.booked_2920,
        "accrued_avgifter": inputs.booked_2940,
        "liability_change_account": rows[0]["liability_change_account"],
      }
    ]
    if len(rows) == 1
    else [],
    booked_2920=inputs.booked_2920,
    booked_2940=inputs.booked_2940,
    bag_order=await dimension_bag_order(books.session, valuation),
  )
  assert (
    TrueUpExpected(
      day_values=[r["day_value_sek"] for r in rows],
      target_2920=plan["computed_liability"],
      target_2940=plan["computed_avgifter"],
      entry_2920=plan["difference_2920"],
      entry_2940=plan["difference_2940"],
    )
    == expected
  )
  # One verifikat: debit 7290 / credit 2920 and debit 7519 / credit 2940 when the target is above what is booked, the
  # reverse below it.
  assert {account: net(plan["lines"], account) for account in ("7290", "2920", "7519", "2940")} == {
    "7290": expected.entry_2920,
    "2920": -expected.entry_2920,
    "7519": expected.entry_2940,
    "2940": -expected.entry_2940,
  }


async def run_convention(books: Books, inputs: ConventionInputs, expected: ConventionExpected) -> None:
  # The scenario's salary_share names the convention: 4,6 % is percent_4_6.
  assert inputs.salary_share == 0.046, f"no vacation_day_value convention for a {inputs.salary_share} salary share"
  await books.employee(birth_year=inputs.birth_year, vacation_rule="sammaloneregeln", monthly_salary=inputs.monthly_salary, semestertillagg_rate=inputs.tillagg)
  row = (await books.valuation(inputs.as_of_date, "percent_4_6", [inputs.days]))["rows"][0]
  assert ConventionExpected(per_day=row["day_value_sek"], liability=row["computed_liability_sek"], avgifter=row["computed_avgifter_sek"]) == expected


async def run_year_close(books: Books, inputs: YearCloseInputs, expected: YearCloseExpected) -> None:
  report = await books.close_year(inputs)
  figures = {**report["rows"][0], **report["sek"]}
  want = {f.name: value for f in fields(expected) if (value := getattr(expected, f.name)) is not None}
  assert {name: figures[name] for name in want} == want


class TestVacationLiabilityScenarios:
  @pytest.mark.parametrize("scenario", scenario_params(LIABILITY_SCENARIOS))
  async def test_scenario(self, scenario: LiabilityScenario, books: Books, monkeypatch: pytest.MonkeyPatch) -> None:
    match scenario.inputs, scenario.expected:
      case DayValueInputs() as inputs, DayValueExpected() as expected:
        assert day_value_sek(dict(inputs.employee)) == expected.day_value
      case PayslipInputs() as inputs, PayslipExpected() as expected:
        monkeypatch.setattr(calculation_engine, "decrypt_personnummer", lambda value: value)
        assert actual_for(run_payslip(inputs), expected) == expected
      case YearCloseInputs() as inputs, YearCloseExpected() as expected:
        await run_year_close(books, inputs, expected)
      case TrueUpInputs() as inputs, TrueUpExpected() as expected:
        await run_true_up(books, inputs, expected)
      case ConventionInputs() as inputs, ConventionExpected() as expected:
        await run_convention(books, inputs, expected)
      case _:
        raise AssertionError(f"{scenario.id}: no runner for {scenario.kind}")
