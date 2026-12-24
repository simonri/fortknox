"""Port of src/lib/salary/__tests__/vacation-liability-valuation.test.ts (16 cases): compute_vacation_liability on real
rows: which runs count by the date, the run being booked, a raise, part-time, hourly procentregeln, the 67+ tier, a hire
during the intjänandeår, and the semesterårsavslut valuing the same liability; and the remeasurement's starting point (a
corrected run's remeasurement is no anchor, a remeasured run adds no accrual), which is reports' booked specification.

As in the TS the trial balance (the booked 2920/2940) is given; the ledger sync before a close is the real one."""

import json
from collections.abc import Iterable
from datetime import date
from typing import Any

import pytest
from api.money import round_ore_double
from api.reports import service as reports
from api.salary.semesterberedning import preview_vacation_year_close
from api.salary.vacation_liability_valuation import VacationLiabilityEmployeeValue, VacationLiabilityValuation, compute_vacation_liability
from api.tests.ledger.conftest import insert_period
from api.tests.salary.conftest import insert_row
from api.tests.salary.payroll_fixtures import PayrollDb, Row, draft_run, employee, line, payroll_db, roster_row

__all__ = ["payroll_db"]

pytestmark = pytest.mark.asyncio

EMP = "emp-1"
JUNE_TO_DECEMBER = [6, 7, 8, 9, 10, 11, 12]
ALL_YEAR = list(range(1, 13))


def staff(emp_id: str = EMP, **over: Any) -> Row:
  """Sammalöneregeln, 30 000 a month full time since 2020-01-01, born 1985, unless given."""
  born = over.pop("born", 1985)
  return employee(
    emp_id, **{"vacation_rule": "sammaloneregeln", "employment_start": "2020-01-01", "personnummer": f"{born}06151234", "vacation_days_saved": 0, **over}
  )


def slip(emp: Row, month: str, *, basis: float | None = None, days: float = 0, status: str = "booked") -> dict[str, Any]:
  """A payslip paid the 25th of `month` (YYYY-MM): `basis` is its semesterunderlag under procentregeln (the run engine's
  breakdown step), `days` the paid vacation days it deducts."""
  run_id = f"run-{month}"
  breakdown = {"steps": [{"label": "Semesteravsättning (procentregeln 12 %)", "input": {"vacation_basis": basis}}]} if basis is not None else None
  sre = roster_row(run_id, emp, vacation_days_taken=days, vacation_paid_days_per_day_off=1, calculation_breakdown=breakdown)
  vacation = line(sre["id"], f"li-{sre['id']}", "vacation", "Semester", 0, quantity=days, vacation_category="paid")
  return {
    "run": draft_run(run_id, int(month[:4]), int(month[5:]), f"{month}-25", status=status),
    "sre": sre,
    "lines": [vacation] if days else [],
  }


def slips(emp: Row, year: int, months: Iterable[int], basis: float = 35000) -> list[dict[str, Any]]:
  return [slip(emp, f"{year}-{month:02d}", basis=basis) for month in months]


async def seed(
  db: PayrollDb, employees: list[Row], payslips: Iterable[dict[str, Any]] = (), *, basis: str = "calendar", policy: dict[str, Any] | None = None
) -> None:
  payslips = list(payslips)
  await db.seed(
    {
      "company_settings": [{"salary_vacation_year_basis": basis, "salary_calculation_policy": policy or {}}],
      "employees": employees,
      "salary_runs": list({p["run"]["id"]: p["run"] for p in payslips}.values()),
      "salary_run_employees": [p["sre"] for p in payslips],
      "salary_line_items": [li for p in payslips for li in p["lines"]],
    }
  )


async def value(db: PayrollDb, as_of_date: str, *, in_flight: str | None = None) -> VacationLiabilityValuation:
  return await compute_vacation_liability(db.session, db.company_id, as_of_date, in_flight_run_id=db.id_of(in_flight) if in_flight else None)


async def only(db: PayrollDb, as_of_date: str, **options: Any) -> VacationLiabilityEmployeeValue:
  [row] = (await value(db, as_of_date, **options))["rows"]
  return row


class TestComputeVacationLiability:
  async def test_sammaloneregeln_after_a_raise_every_day_at_the_new_salary_and_leave_counts_by_the_date(self, payroll_db: PayrollDb) -> None:
    emp = staff(monthly_salary=33000)
    # July's leave is counted by 30 September; October's is not yet.
    await seed(payroll_db, [emp], [slip(emp, "2026-07", days=10), slip(emp, "2026-10", days=5)])
    valuation = await value(payroll_db, "2026-09-30")
    [row] = valuation["rows"]
    assert row["days"]["current_year_days"] == pytest.approx(25 * 273 / 365 - 10, abs=5e-5)
    assert row["day_value_sek"] == round_ore_double(33000 / 21 + 33000 * 0.0043)
    assert row["computed_liability_sek"] == round_ore_double(row["days"]["total_days"] * row["day_value_sek"])
    assert row["computed_avgifter_sek"] == round_ore_double(row["computed_liability_sek"] * 0.3142)
    assert valuation["totals"]["computed_liability"] == row["computed_liability_sek"]

  async def test_the_run_being_booked_counts_as_booked(self, payroll_db: PayrollDb) -> None:
    """Its leave relieves the liability it is valued in."""
    emp = staff()
    await seed(payroll_db, [emp], [slip(emp, "2026-09", days=4, status="paid")])
    without = await only(payroll_db, "2026-09-25")
    with_run = await only(payroll_db, "2026-09-25", in_flight="run-2026-09")
    assert round_ore_double(without["days"]["total_days"] - with_run["days"]["total_days"]) == 4

  async def test_part_time_a_day_of_the_pay_earned_at_the_employment_degree(self, payroll_db: PayrollDb) -> None:
    await seed(payroll_db, [staff(employment_degree=50, monthly_salary=40000)])
    row = await only(payroll_db, "2026-12-31")
    assert row["day_value_sek"] == round_ore_double(20000 / 21 + 20000 * 0.0043)
    assert row["computed_liability_sek"] == round_ore_double(25 * row["day_value_sek"])

  async def test_the_4_6_percent_convention_prices_the_sammaloneregeln_day(self, payroll_db: PayrollDb) -> None:
    await seed(payroll_db, [staff()], policy={"vacation_day_value": "percent_4_6"})
    valuation = await value(payroll_db, "2026-12-31")
    assert valuation["day_value_policy"] == "percent_4_6"
    assert valuation["rows"][0]["day_value_sek"] == round_ore_double(30000 * 0.046 + 30000 * 0.0043)

  async def test_a_67_plus_liability_at_the_year_end_settles_next_year_at_the_reduced_rate(self, payroll_db: PayrollDb) -> None:
    await seed(payroll_db, [staff(born=1959)])
    mid_year, year_end = await only(payroll_db, "2026-06-30"), await only(payroll_db, "2026-12-31")
    assert (mid_year["avgifter_rate"], year_end["avgifter_rate"]) == (0.3142, 0.1021)
    assert year_end["computed_avgifter_sek"] == round_ore_double(year_end["computed_liability_sek"] * 0.1021)

  async def test_hourly_procentregeln_statutory_the_earning_year_per_day_plus_this_years_semesterunderlag(self, payroll_db: PayrollDb) -> None:
    emp = staff(vacation_rule="procentregeln", salary_type="hourly", monthly_salary=None, hourly_rate=180)
    earning_year = [*slips(emp, 2025, range(4, 13), 20000), *slips(emp, 2026, range(1, 4), 20000)]
    this_year = [slip(emp, f"2026-{month:02d}", basis=22000, days=5 if month == 7 else 0) for month in range(4, 10)]
    await seed(payroll_db, [emp], [*earning_year, *this_year], basis="statutory_apr_mar")
    row = await only(payroll_db, "2026-09-30")
    assert (row["day_value_basis"], row["day_value_sek"]) == ("earning_year", 1152)
    # 25 entitled (employed all year) - 5 taken = 20 days at 1 152, plus 12 % of 132 000.
    assert row["computed_liability_sek"] == round_ore_double(20 * 1152 + 0.12 * 132000)
    assert (row["valued_days"], row["earning_sek"]) == (20, 15840)


def booked_balance(monkeypatch: pytest.MonkeyPatch, liability: float, avgifter: float) -> None:
  async def trial_balance(*_: Any, **__: Any) -> dict[str, Any]:
    return {
      "rows": [
        {"account_number": "2920", "closing_credit": liability, "closing_debit": 0},
        {"account_number": "2940", "closing_credit": avgifter, "closing_debit": 0},
      ]
    }

  monkeypatch.setattr(reports, "generate_trial_balance", trial_balance)


async def open_2025(db: PayrollDb, *, entitled: int, taken: int, saved: dict[str, int]) -> None:
  """The employee's open 2025 ledger row and the 2025 fiscal period."""
  await insert_row(
    db.session,
    "employee_vacation_balances",
    {
      "company_id": db.company_id,
      "employee_id": db.id_of(EMP),
      "vacation_year_start": date(2025, 1, 1),
      "entitled_days": entitled,
      "accrued_days": 0,
      "taken_days": taken,
      "saved_days": json.dumps(saved),
      "forced_payout_days": 0,
      "status": "open",
    },
  )
  await insert_period(db.session, db.company_id, db.user.id, start=date(2025, 1, 1), end=date(2025, 12, 31))


async def close_2025(db: PayrollDb) -> dict[str, Any]:
  close = await preview_vacation_year_close(db.session, db.company_id, "2025-01-01")
  assert close["ok"] is True, close
  data: dict[str, Any] = close["data"]
  return data


class TestAHireDuringTheIntjanandear:
  """Semesterlagen 7 § and 16 b §."""

  @staticmethod
  def _hire(emp_id: str = EMP, start: str = "2026-06-01") -> Row:
    return staff(emp_id, vacation_rule="procentregeln", monthly_salary=35000, employment_start=start)

  async def test_calendar_two_hires_on_1_june_owe_15_days_at_1_960_each(self, payroll_db: PayrollDb) -> None:
    hires = [self._hire("emp-1"), self._hire("emp-2")]
    await seed(payroll_db, hires, [p for hire in hires for p in slips(hire, 2026, JUNE_TO_DECEMBER)])
    valuation = await value(payroll_db, "2026-12-31")
    assert len(valuation["rows"]) == 2
    for row in valuation["rows"]:
      assert row["days"]["current_year_days"] == 15
      # 12 % of 7 x 35 000: from the payslips, not today's pay.
      assert (row["day_value_sek"], row["valued_days"], row["earning_sek"], row["computed_liability_sek"]) == (1960, 15, 0, 29400)
      assert row["day_value_basis"] == "earning_year"
    assert valuation["totals"] == {"computed_liability": 58800, "computed_avgifter": round_ore_double(2 * round_ore_double(29400 * 0.3142))}

  async def test_calendar_a_month_without_a_payslip_falls_back_to_todays_pay_flagged(self, payroll_db: PayrollDb) -> None:
    hire = self._hire()
    await seed(payroll_db, [hire], slips(hire, 2026, [6, 7, 9, 10, 11, 12]))
    row = await only(payroll_db, "2026-12-31")
    assert (row["day_value_basis"], row["day_value_sek"], row["computed_liability_sek"]) == ("current_pay", 2016, 15 * 2016)

  async def test_calendar_a_sammaloneregeln_hire_on_1_june_owes_15_days(self, payroll_db: PayrollDb) -> None:
    await seed(payroll_db, [staff(monthly_salary=35000, employment_start="2026-06-01")])
    row = await only(payroll_db, "2026-12-31")
    day_value = round_ore_double(35000 / 21 + 35000 * 0.0043)
    assert (row["days"]["total_days"], row["day_value_sek"], row["computed_liability_sek"]) == (15, day_value, round_ore_double(15 * day_value))

  async def test_calendar_an_employee_of_the_whole_year_25_days_at_2_016(self, payroll_db: PayrollDb) -> None:
    emp = self._hire(start="2020-01-01")
    await seed(payroll_db, [emp], slips(emp, 2026, ALL_YEAR))
    row = await only(payroll_db, "2026-12-31")
    assert (row["day_value_sek"], row["valued_days"], row["computed_liability_sek"], row["day_value_basis"]) == (2016, 25, 50400, "earning_year")

  async def test_statutory_an_employee_of_the_whole_year_owed_days_plus_the_running_years_12_percent(self, payroll_db: PayrollDb) -> None:
    emp = self._hire(start="2020-01-01")
    await seed(payroll_db, [emp], [*slips(emp, 2025, range(4, 13)), *slips(emp, 2026, ALL_YEAR)], basis="statutory_apr_mar")
    row = await only(payroll_db, "2026-12-31")
    assert (row["day_value_sek"], row["valued_days"], row["earning_sek"], row["computed_liability_sek"]) == (2016, 25, 37800, 25 * 2016 + 37800)

  async def test_the_year_close_values_the_hire_the_same_and_gives_25_days_next_year(self, payroll_db: PayrollDb, monkeypatch: pytest.MonkeyPatch) -> None:
    hire = self._hire(start="2025-06-01")
    await seed(payroll_db, [hire], slips(hire, 2025, JUNE_TO_DECEMBER))
    # 214/365 x 25, rounded up: what the ledger sync writes.
    await open_2025(payroll_db, entitled=15, taken=0, saved={})
    booked_balance(monkeypatch, 29400, round_ore_double(29400 * 0.3142))
    close = await close_2025(payroll_db)
    [row] = close["rows"]
    assert (row["remaining_days"], row["day_value_sek"], row["computed_liability_sek"], row["next_year_entitled"]) == (15, 1960, 29400, 25)
    # The per-run accruals (12 % of each payslip) already hold it: nothing to adjust.
    assert close["sek"]["drift_2920"] == 0


async def test_the_close_values_what_a_remeasurement_booked_on_the_year_end_so_its_drift_is_nil(
  payroll_db: PayrollDb, monkeypatch: pytest.MonkeyPatch
) -> None:
  # Born mid-1958: 67 at the start of 2026, the year the 2025 liability settles in.
  emp = staff(born=1958)
  await seed(payroll_db, [emp], [slip(emp, "2025-07", days=15)])
  await open_2025(payroll_db, entitled=25, taken=15, saved={"2024": 3})
  # A remeasured company: 2920/2940 hold the computed liability of 31 December.
  remeasured = await value(payroll_db, "2025-12-31")
  assert remeasured["rows"][0]["days"]["total_days"] == 13
  liability, avgifter = remeasured["totals"]["computed_liability"], remeasured["totals"]["computed_avgifter"]
  booked_balance(monkeypatch, liability, avgifter)

  close = await close_2025(payroll_db)
  assert (close["sek"]["computed_liability"], close["sek"]["computed_avgifter"]) == (liability, avgifter)
  assert (close["sek"]["drift_2920"], close["sek"]["drift_2940"], close["sek"]["adjustment_needed"]) == (0, 0, False)
  # The 67+ tier of the settlement year, in both.
  assert close["rows"][0]["avgifter_rate"] == remeasured["rows"][0]["avgifter_rate"] == 0.1021


@pytest.mark.needs_stub("api.reports.service.generate_booked_vacation_spec")
class TestTheRemeasurementsStartingPoint:
  """generateBookedVacationSpec, over the stored remeasurements and accruals. `remeasured_at` is the TS's remeasuredAt."""

  @staticmethod
  async def _spec(db: PayrollDb, accruals: dict[str, float], remeasured: dict[str, float], corrected: tuple[str, ...] = ()) -> dict[str, Any]:
    emp = staff()
    payslips = [slip(emp, month, status="corrected" if month in corrected else "booked") for month in sorted({*accruals, *remeasured})]
    for payslip in payslips:
      accrual = accruals.get(payslip["run"]["payment_date"][:7], 0)
      payslip["sre"] |= {"vacation_accrual": accrual, "vacation_accrual_avgifter": round_ore_double(accrual * 0.3142), "avgifter_rate": 0.3142}
    await seed(db, [emp], payslips)
    for month, liability in remeasured.items():
      row = {"employee_id": db.id_of(EMP), "computed_liability_sek": liability, "computed_avgifter_sek": round_ore_double(liability * 0.3142)}
      await insert_row(
        db.session,
        "vacation_liability_remeasurements",
        {
          "company_id": db.company_id,
          "as_of_date": date.fromisoformat(f"{month}-25"),
          "kind": "salary_run",
          "salary_run_id": db.id_of(f"run-{month}"),
          "report": json.dumps({"rows": [row]}),
        },
      )
    return await reports.generate_booked_vacation_spec(db.session, db.company_id, "2026-06-30")

  async def test_starts_from_the_latest_standing_remeasurement_and_adds_only_later_accruals(self, payroll_db: PayrollDb) -> None:
    spec = await self._spec(payroll_db, {"2026-04": 900, "2026-05": 900, "2026-06": 1100}, {"2026-05": 15000})
    assert spec["remeasured_at"] == "2026-05-25"
    # 15 000 at the anchor, plus June's accrual (an accrual-method run).
    assert spec["rows"][0]["accrued_amount"] == 16100

  async def test_a_corrected_runs_remeasurement_is_no_anchor(self, payroll_db: PayrollDb) -> None:
    """Its vouchers were reversed: the earlier one stands again."""
    spec = await self._spec(payroll_db, {"2026-05": 900}, {"2026-05": 15000, "2026-06": 18000}, corrected=("2026-06",))
    assert spec["remeasured_at"] == "2026-05-25"
    assert spec["rows"][0]["accrued_amount"] == 15000

  async def test_a_remeasured_run_adds_no_accrual_of_its_own(self, payroll_db: PayrollDb) -> None:
    spec = await self._spec(payroll_db, {"2026-06": 1100}, {"2026-06": 16000})
    assert (spec["rows"][0]["accrued_amount"], spec["rows"][0]["accrued_avgifter"]) == (16000, round_ore_double(16000 * 0.3142))
