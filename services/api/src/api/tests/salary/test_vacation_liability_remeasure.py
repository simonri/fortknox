"""Port of src/lib/salary/__tests__/vacation-liability-remeasure.test.ts (33 cases): the pure pieces of the
semesterlöneskuld's remeasurement: which days are owed on a date, what a day is worth (day_value_sek, the procentregeln
earning year), the avgifter tier, and the verifikat the difference to the booked balance becomes. The order of its cost
lines is test_vacation_liability_plan.py's."""

from typing import Any

import pytest
from api.dimensions.resolver import dimensions_bag_key
from api.money import round_ore_double, to_double
from api.salary.personnummer import encrypt_personnummer
from api.salary.procentregeln_liability import (
  ProcentregelnLiabilitySek,
  ProcentregelnLiabilityValue,
  procentregeln_liability_sek,
  procentregeln_liability_value,
)
from api.salary.semesterberedning import day_value_sek
from api.salary.vacation_days_pay import ProcentregelnBasisPayslip
from api.salary.vacation_ledger import compute_entitled_days
from api.salary.vacation_liability_days import VacationLiabilityDays, liability_avgifter_rate, liability_settlement_year, vacation_liability_days
from api.salary.vacation_liability_plan import RemeasurePlan, build_remeasure_plan

MONTHLY: dict[str, Any] = {
  "vacation_rule": "sammaloneregeln",
  "vacation_days_per_year": 25,
  "vacation_pay_rate": None,
  "salary_type": "monthly",
  "monthly_salary": 30000,
  "employment_degree": 100,
  "hourly_rate": None,
  "hours_per_week": 40,
  "workdays_per_week": 5,
  "semestertillagg_rate": 0.0043,
}


def owed(basis: str, as_of_date: str, *, entitled: float, taken: float, **overrides: Any) -> VacationLiabilityDays:
  given = {
    "year_start": "2026-04-01" if basis == "statutory_apr_mar" else "2026-01-01",
    "saved_days": 0,
    "vacation_days_per_year": 25,
    "employment_start": "2020-01-01",
    "employment_end": None,
    **overrides,
  }
  return vacation_liability_days(basis=basis, as_of_date=as_of_date, entitled_days=entitled, taken_days=taken, **given)


class TestVacationLiabilityDays:
  def test_calendar_the_earned_share_minus_days_taken(self) -> None:
    days = owed("calendar", "2026-06-30", entitled=25, taken=5)
    # 181 of 365 days passed: 12,3973 days earned, 5 taken.
    assert days["current_year_days"] == pytest.approx(25 * (181 / 365) - 5, abs=5e-5)
    assert days["earning_days"] == 0

  def test_calendar_the_year_end_holds_the_whole_entitlement(self) -> None:
    assert owed("calendar", "2026-12-31", entitled=25, taken=18, saved_days=3) == {
      "current_year_days": 7,
      "current_year_earned_days": 25,
      "saved_days": 3,
      "earning_days": 0,
      "unclosed_year_days": 0,
      "total_days": 10,
    }

  def test_calendar_a_forskott_is_not_netted_against_saved_days(self) -> None:
    days = owed("calendar", "2026-03-31", entitled=25, taken=15, saved_days=2)
    assert (days["current_year_days"], days["total_days"]) == (0, 2)

  def test_calendar_a_hire_earns_over_the_employed_part_of_the_year(self) -> None:
    # 92 of the 184 employed days have passed.
    assert owed("calendar", "2026-09-30", entitled=25, taken=0, employment_start="2026-07-01")["current_year_days"] == 12.5

  def test_statutory_untaken_days_plus_those_earned_toward_the_next_year(self) -> None:
    days = owed("statutory_apr_mar", "2026-09-30", entitled=25, taken=10, unclosed_year_days=1)
    # 1 April to 30 September: 183 of 365 days.
    earning = (183 / 365) * 25
    assert (days["current_year_days"], days["unclosed_year_days"]) == (15, 1)
    assert days["earning_days"] == pytest.approx(earning, abs=5e-5)
    assert days["total_days"] == pytest.approx(15 + earning + 1, abs=5e-4)

  def test_statutory_the_last_day_earns_the_next_year_in_full_rounded_up(self) -> None:
    # 294 of 365 days employed: 20,14 days, rounded up to 21.
    assert owed("statutory_apr_mar", "2027-03-31", entitled=0, taken=0, employment_start="2026-06-10")["earning_days"] == 21


class TestAvgifter:
  @pytest.mark.parametrize(("as_of", "year"), [("2026-06-30", 2026), ("2026-12-31", 2027), ("2027-03-31", 2027)])
  def test_provisions_at_the_rates_of_the_day_after(self, as_of: str, year: int) -> None:
    assert liability_settlement_year(as_of) == year

  @pytest.mark.parametrize(
    ("born", "year", "rate"),
    [
      # Born mid-1959: 66 at the start of 2026, 67 at the start of 2027.
      (1959, 2026, 0.3142),
      (1959, 2027, 0.1021),
      (1937, 2027, 0),
      (1990, 2027, 0.3142),
    ],
  )
  def test_a_67_year_old_is_provisioned_at_the_alderspensionsavgift_only(self, born: int, year: int, rate: float) -> None:
    assert liability_avgifter_rate(encrypt_personnummer(f"{born}06151234"), year) == rate

  def test_an_absent_or_unreadable_personnummer_reads_the_full_rate(self) -> None:
    assert liability_avgifter_rate(None, 2027) == 0.3142
    assert liability_avgifter_rate("garbage", 2027) == 0.3142


class TestSammaloneregelnDayValue:
  def test_daily_divisor(self) -> None:
    assert day_value_sek(MONTHLY) == round_ore_double(30000 / 21 + 30000 * 0.0043)
    assert day_value_sek(MONTHLY, "daily_divisor") == 1557.57

  def test_percent_4_6(self) -> None:
    assert day_value_sek(MONTHLY, "percent_4_6") == round_ore_double(30000 * 0.046 + 30000 * 0.0043)
    assert day_value_sek({**MONTHLY, "semestertillagg_rate": 0.008}, "percent_4_6") == round_ore_double(30000 * 0.054)

  def test_part_time_a_day_of_the_pay_earned(self) -> None:
    half_time = {**MONTHLY, "employment_degree": 50}
    assert day_value_sek(half_time) == round_ore_double(15000 / 21 + 15000 * 0.0043)
    assert day_value_sek(half_time, "percent_4_6") == round_ore_double(15000 * 0.046 + 15000 * 0.0043)

  def test_percent_4_6_is_per_paid_day_whatever_the_week(self) -> None:
    assert day_value_sek({**MONTHLY, "workdays_per_week": 4}, "percent_4_6") == day_value_sek(MONTHLY, "percent_4_6")

  def test_a_raise_revalues_every_day_owed(self) -> None:
    after = day_value_sek({**MONTHLY, "monthly_salary": 33000})
    assert after == round_ore_double(33000 / 21 + 33000 * 0.0043)
    assert after > day_value_sek(MONTHLY)


def payslips(first: str, count: int, basis: float, status: str = "booked") -> list[ProcentregelnBasisPayslip]:
  """Procentregeln payslips of `basis` each, paid the 25th from the month `first` (YYYY-MM)."""
  start = int(first[:4]) * 12 + int(first[5:7]) - 1
  months = [f"{n // 12}-{n % 12 + 1:02d}" for n in range(start, start + count)]
  return [ProcentregelnBasisPayslip(f"run-{month}", f"{month}-25", status, basis) for month in months]


def value_of(
  basis: str, as_of_date: str, slips: list[ProcentregelnBasisPayslip], *, employment_start: str = "2020-01-01", in_flight_run_id: str | None = None
) -> ProcentregelnLiabilityValue:
  employee = {"vacation_days_per_year": 25, "vacation_pay_rate": None, "employment_start": employment_start, "employment_end": None}
  return procentregeln_liability_value(employee=employee, basis=basis, as_of_date=as_of_date, payslips=slips, in_flight_run_id=in_flight_run_id)


def held(*, current: float = 0, earning: float = 0) -> VacationLiabilityDays:
  return {"current_year_days": current, "saved_days": 0, "earning_days": earning, "unclosed_year_days": 0, "total_days": current + earning}


class TestProcentregelnOnTheEarningYear:
  """Days valued on the earning year's pay (Semesterlagen 16 b §)."""

  def test_vl_09_a_raise_does_not_revalue_the_days_owed(self) -> None:
    value = value_of("calendar", "2026-06-30", payslips("2025-01", 12, 40000))
    assert value.per_day == 2304
    estimate = day_value_sek({**MONTHLY, "vacation_rule": "procentregeln", "monthly_salary": 42000})
    assert estimate == 2419.2
    assert procentregeln_liability_sek(held(current=15), value, estimate) == ProcentregelnLiabilitySek(2304, 15, 34560, True)
    # The estimate from today's salary would have overstated 2920 by 1 728 kr.
    assert round_ore_double(15 * estimate) == 36288

  def test_falls_back_to_the_estimate_when_a_month_of_the_earning_year_is_missing(self) -> None:
    value = value_of("calendar", "2026-06-30", payslips("2025-01", 11, 40000))
    assert value.per_day is None
    assert procentregeln_liability_sek(held(current=10), value, 2419.2) == ProcentregelnLiabilitySek(2419.2, 10, 24192, False)

  def test_statutory_adds_twelve_percent_of_this_years_semesterunderlag(self) -> None:
    # Earning year April 2025 to March 2026: 12 x 20 000; this year April to September: 6 x 22 000.
    value = value_of("statutory_apr_mar", "2026-09-30", [*payslips("2025-04", 12, 20000), *payslips("2026-04", 6, 22000)])
    assert value.per_day == round_ore_double((0.12 * 240000) / 25)
    assert value.earning_sek == round_ore_double(0.12 * 132000)
    sek = procentregeln_liability_sek(held(current=20, earning=12.5342), value, 9999)
    assert (sek.liability, sek.from_earning_year) == (round_ore_double(20 * 1152 + 15840), True)

  def test_a_passed_month_without_a_booked_payslip_is_unknown_and_the_run_being_booked_counts(self) -> None:
    slips = [*payslips("2025-04", 12, 20000), *payslips("2026-04", 5, 22000), *payslips("2026-09", 1, 22000, "paid")]
    # September's run is paid but not booked: not counted, and August is the last month that must be there, so the year
    # is still known.
    assert value_of("statutory_apr_mar", "2026-09-30", slips).earning_sek == round_ore_double(0.12 * 110000)
    in_flight = value_of("statutory_apr_mar", "2026-09-30", slips, in_flight_run_id="run-2026-09")
    assert in_flight.earning_sek == round_ore_double(0.12 * 132000)
    gap = [p for p in slips if p.payment_date != "2026-06-25"]
    assert value_of("statutory_apr_mar", "2026-09-30", gap).earning_sek is None


class TestProcentregelnHireDuringACalendarYear:
  """A hire during a sammanfallande calendar year (Semesterlagen 7 §, 16 b §): 35 000 kr a month from 1 June 2026."""

  HIRED = "2026-06-01"
  VETERAN = "2020-01-01"
  # Today's-pay estimate: 35 000 x 12 x 12 % / 25.
  ESTIMATE = 2016

  def days(self, as_of_date: str, taken: float = 0, employment_start: str = HIRED, basis: str = "calendar") -> VacationLiabilityDays:
    year_start = "2026-01-01" if basis == "calendar" else "2026-04-01"
    entitled = compute_entitled_days(basis, year_start, 25, employment_start)
    return owed(basis, as_of_date, entitled=entitled, taken=taken, employment_start=employment_start)

  def value(
    self, as_of_date: str, slips: list[ProcentregelnBasisPayslip], employment_start: str = HIRED, basis: str = "calendar"
  ) -> ProcentregelnLiabilityValue:
    return value_of(basis, as_of_date, slips, employment_start=employment_start)

  def test_the_year_end_twelve_percent_of_the_seven_months_pay(self) -> None:
    value = self.value("2026-12-31", payslips("2026-06", 7, 35000))
    # The payout has no day value for a year not wholly employed; the running year's semesterlön is 12 % x 245 000.
    assert value == ProcentregelnLiabilityValue("calendar", None, 29400)
    days = self.days("2026-12-31")
    assert (days["current_year_days"], days.get("current_year_earned_days")) == (15, 15)
    assert procentregeln_liability_sek(days, value, self.ESTIMATE) == ProcentregelnLiabilitySek(1960, 15, 29400, True)

  def test_mid_year_the_pay_fallen_due_over_the_days_earned_so_far(self) -> None:
    value = self.value("2026-09-30", payslips("2026-06", 4, 35000))
    assert value.earning_sek == 16800
    days = self.days("2026-09-30")
    # 122 of the 214 employed days have passed: 15 x 122 / 214.
    assert days.get("current_year_earned_days") == 8.5514
    sek = procentregeln_liability_sek(days, value, self.ESTIMATE)
    # Priced per day like the payout: within an öre of the 16 800 earned.
    assert (sek.day_value, sek.liability, sek.from_earning_year) == (round_ore_double(16800 / 8.5514), 16799.99, True)

  def test_days_taken_were_paid_and_the_rest_stays_owed(self) -> None:
    value = self.value("2026-12-31", payslips("2026-06", 7, 35000))
    assert procentregeln_liability_sek(self.days("2026-12-31", 5), value, self.ESTIMATE) == ProcentregelnLiabilitySek(1960, 10, 19600, True)

  def test_a_month_without_a_booked_payslip_takes_the_estimate(self) -> None:
    value = self.value("2026-12-31", [p for p in payslips("2026-06", 7, 35000) if p.payment_date != "2026-08-25"])
    assert value.earning_sek is None
    assert procentregeln_liability_sek(self.days("2026-12-31"), value, self.ESTIMATE) == ProcentregelnLiabilitySek(self.ESTIMATE, 15, 30240, False)

  def test_a_veteran_keeps_the_payouts_day_value(self) -> None:
    year_end = self.value("2026-12-31", payslips("2026-01", 12, 35000), self.VETERAN)
    days = self.days("2026-12-31", 0, self.VETERAN)
    assert procentregeln_liability_sek(days, year_end, self.ESTIMATE) == ProcentregelnLiabilitySek(2016, 25, 50400, True)
    # Mid-year after a raise: last year's 2 304 a day, as the payout pays them, not this year's 12 %.
    mid_year = self.value("2026-09-30", [*payslips("2025-01", 12, 40000), *payslips("2026-01", 9, 42000)], self.VETERAN)
    days = self.days("2026-09-30", 0, self.VETERAN)
    expected = ProcentregelnLiabilitySek(2304, round_ore_double(days["total_days"]), round_ore_double(days["total_days"] * 2304), True)
    assert procentregeln_liability_sek(days, mid_year, self.ESTIMATE) == expected

  def test_a_veteran_without_last_years_payslips_is_valued_on_the_running_year(self) -> None:
    mid_year = self.value("2026-09-30", payslips("2026-01", 9, 35000), self.VETERAN)
    assert mid_year == ProcentregelnLiabilityValue("calendar", None, 37800)
    days = self.days("2026-09-30", 0, self.VETERAN)
    sek = procentregeln_liability_sek(days, mid_year, self.ESTIMATE)
    assert sek.day_value == round_ore_double(37800 / days.get("current_year_earned_days", 0))
    # 12 % of the nine months' pay, within an öre, and no longer called an estimate.
    assert abs(sek.liability - 37800) <= 0.05
    assert sek.from_earning_year is True
    # The year end has the whole year: the payout's day value, the same 2 016.
    year_end = self.value("2026-12-31", payslips("2026-01", 12, 35000), self.VETERAN)
    days = self.days("2026-12-31", 0, self.VETERAN)
    assert procentregeln_liability_sek(days, year_end, self.ESTIMATE) == ProcentregelnLiabilitySek(2016, 25, 50400, True)

  def test_days_of_an_unclosed_year_keep_the_estimate(self) -> None:
    days: VacationLiabilityDays = {
      "current_year_days": 10,
      "current_year_earned_days": 10,
      "saved_days": 0,
      "earning_days": 0,
      "unclosed_year_days": 3,
      "total_days": 13,
    }
    value = ProcentregelnLiabilityValue("calendar", None, 20000)
    expected = ProcentregelnLiabilitySek(self.ESTIMATE, 3, round_ore_double(3 * self.ESTIMATE + 10 * 2000), False)
    assert procentregeln_liability_sek(days, value, self.ESTIMATE) == expected

  def test_statutory_a_hire_whose_days_are_still_being_earned(self) -> None:
    value = self.value("2026-12-31", payslips("2026-06", 7, 35000), basis="statutory_apr_mar")
    assert value == ProcentregelnLiabilityValue("statutory_apr_mar", None, 29400)
    days = self.days("2026-12-31", basis="statutory_apr_mar")
    assert (days["current_year_days"], days["earning_days"]) == (0, 14.6575)
    assert procentregeln_liability_sek(days, value, self.ESTIMATE) == ProcentregelnLiabilitySek(self.ESTIMATE, 0, 29400, True)


def employee_value(employee_id: str, liability: float, avgifter: float = 0, **overrides: Any) -> Any:
  return {
    "employee_id": employee_id,
    "employee_name": employee_id,
    "vacation_rule": "sammaloneregeln",
    "liability_change_account": "7290",
    "default_dimensions": None,
    "days": held(),
    "day_value_sek": 0,
    "valued_days": 0,
    "earning_sek": 0,
    "day_value_basis": "current_pay",
    "variable_vacation_pay_sek": 0,
    "computed_liability_sek": liability,
    "avgifter_rate": 0.3142,
    "computed_avgifter_sek": avgifter,
    **overrides,
  }


def spec(employee_id: str, accrued: float, avgifter: float, account: Any = "7290") -> Any:
  return {
    "employee_id": employee_id,
    "employee_name": employee_id,
    "accrued_amount": accrued,
    "accrued_avgifter": avgifter,
    "liability_change_account": account,
  }


def plan_of(rows: list[Any], booked_spec: list[Any], booked_2920: float, booked_2940: float) -> RemeasurePlan:
  valuation: Any = {
    "as_of_date": "2026-10-25",
    "basis": "calendar",
    "vacation_year_start": "2026-01-01",
    "day_value_policy": "daily_divisor",
    "settlement_year": 2026,
    "rows": rows,
    "totals": {
      "computed_liability": round_ore_double(sum(r["computed_liability_sek"] for r in rows)),
      "computed_avgifter": round_ore_double(sum(r["computed_avgifter_sek"] for r in rows)),
    },
  }
  bags = [dimensions_bag_key(bag) for bag in (None, {"1": "GBG"}, {"1": "STHLM"})]
  return build_remeasure_plan(valuation, booked_spec, booked_2920=booked_2920, booked_2940=booked_2940, bag_order=bags.index)


def lines(plan: RemeasurePlan, account: str | None = None) -> list[tuple[str, float, float]]:
  """(account, debit, credit) of the plan's lines, or of one account's."""
  return [
    (line["account_number"], to_double(line["debit_amount"]), to_double(line["credit_amount"]))
    for line in plan["lines"]
    if account in (None, line["account_number"])
  ]


class TestBuildRemeasurePlan:
  """The verifikat of the difference."""

  def test_the_first_catch_up_tops_the_accrued_balance_up(self) -> None:
    plan = plan_of([employee_value("a", 14000, 4398.8)], [spec("a", 10000, 3142)], 10000, 3142)
    assert (plan["difference_2920"], plan["difference_2940"]) == (4000, 1256.8)
    assert lines(plan) == [("7290", 4000, 0), ("2920", 0, 4000), ("7519", 1256.8, 0), ("2940", 0, 1256.8)]
    liability, avgifter = "Semesterlöneskuld, förändring", "Sociala avgifter på semesterlöneskuld, förändring"
    assert [line["line_description"] for line in plan["lines"]] == [liability, liability, avgifter, avgifter]
    assert not any("dimensions" in line for line in plan["lines"])

  def test_vacation_taken_debits_2920_and_credits_the_cost_account(self) -> None:
    plan = plan_of([employee_value("a", 6000, 1885.2)], [spec("a", 14000, 4398.8)], 14000, 4398.8)
    assert lines(plan) == [("7290", 0, 8000), ("2920", 8000, 0), ("7519", 0, 2513.6), ("2940", 2513.6, 0)]

  def test_books_each_employee_on_their_own_category(self) -> None:
    rows = [employee_value("arbetare", 9500, liability_change_account="7090"), employee_value("tjansteman", 10500)]
    plan = plan_of(rows, [spec("arbetare", 10000, 0, "7090"), spec("tjansteman", 10000, 0)], 20000, 0)
    # The two cancel on 2920: no liability line.
    assert lines(plan) == [("7090", 0, 500), ("7290", 500, 0)]

  def test_what_2920_holds_beyond_the_shares_is_spread_pro_rata(self) -> None:
    # A manual entry put 400 kr more on 2920 than the runs explain.
    plan = plan_of([employee_value("a", 3000), employee_value("b", 1000)], [spec("a", 3000, 0), spec("b", 1000, 0)], 4400, 0)
    assert plan["difference_2920"] == -400
    assert [row["adjustment_2920"] for row in plan["rows"]] == [-300, -100]
    assert lines(plan, "2920") == [("2920", 400, 0)]

  def test_splits_the_cost_side_per_dimensions_bag(self) -> None:
    rows = [employee_value("a", 1000, default_dimensions={"1": "STHLM"}), employee_value("b", 2000, default_dimensions={"1": "GBG"})]
    plan = plan_of(rows, [], 0, 0)
    costs = [(line.get("dimensions"), line["debit_amount"]) for line in plan["lines"] if line["account_number"] == "7290"]
    assert costs == [({"1": "GBG"}, 2000), ({"1": "STHLM"}, 1000)]
    [liability] = [line for line in plan["lines"] if line["account_number"] == "2920"]
    assert (liability["credit_amount"], "dimensions" in liability) == (3000, False)

  def test_books_nothing_within_a_krona(self) -> None:
    plan = plan_of([employee_value("a", 10000.6, 3142.2)], [spec("a", 10000, 3142)], 10000, 3142)
    assert (plan["lines"], plan["difference_2920"]) == ([], 0.6)

  def test_a_liability_with_nobody_behind_it_books_on_7290_without_dimensions(self) -> None:
    plan = plan_of([], [], 2500, 0)
    assert lines(plan) == [("7290", 0, 2500), ("2920", 2500, 0)]
    assert not any("dimensions" in line for line in plan["lines"])

  def test_every_voucher_balances(self) -> None:
    rows = [
      employee_value("a", 1234.56, 387.9, liability_change_account="7090"),
      employee_value("b", 7654.32, 781.51, avgifter_rate=0.1021),
    ]
    plan = plan_of(rows, [spec("a", 1000, 314.2, "7090"), spec("b", 5000, 510.5)], 6100.01, 830)
    debit = sum(line["debit_amount"] for line in plan["lines"])
    assert debit == sum(line["credit_amount"] for line in plan["lines"])
    assert debit > 0
