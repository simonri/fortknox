"""Port of src/lib/salary/__tests__/vacation-days-pay.test.ts (31 cases): pay derived from vacation days taken (issue #85).

Every expected figure is worked by hand from Semesterlagen (1977:480):
- 16 a §: semestertillägg "för varje betald semesterdag ... 0,43 procent av månadslönen"; the monthly salary runs on.
- 16 b §: semesterlön = 12 % of the pay of the intjänandeår, per paid day that total / the paid days earned (7 §); the
  salary for the days goes.
- 22 §: sparade dagar count as earned in the most recent intjänandeår.
- 8 §: days without semesterlön; the deduction is the engine's dagslön.
- 12 a §: on a short week one day off uses more than one paid day."""

from dataclasses import replace
from typing import Any

import pytest
from api.salary.vacation_days_pay import (
  DerivedVacationPayRow,
  ProcentregelnBasisPayslip,
  ProcentregelnDayValue,
  VacationDaysOff,
  VacationDaysPay,
  VacationPayReason,
  derive_vacation_days_pay,
  is_days_only_vacation_line,
  paid_like_days_off,
  procentregeln_basis_from_breakdown,
  procentregeln_day_value,
  vacation_days_off,
)

# A known day value: 12 % of 480 000 kr over 25 earned days = 2 304 kr.
KNOWN_2304 = ProcentregelnDayValue(year_start="2025-04-01", year_label="2025/2026", base=480000, rate=0.12, earned_days=25, payslips=12, per_day=2304)
NOTHING = VacationDaysPay([], [])


def derive(days: VacationDaysOff, **overrides: Any) -> VacationDaysPay | VacationPayReason:
  given = {
    "vacation_rule": "sammaloneregeln",
    "salary_type": "monthly",
    "monthly_salary": 40000,
    "semestertillagg_rate": 0.0043,
    "daily_divisor": 21,
    "paid_days_per_day_off": 1,
    **overrides,
  }
  return derive_vacation_days_pay(days=days, **given)


def priced(days: VacationDaysOff, **overrides: Any) -> VacationDaysPay:
  result = derive(days, **overrides)
  assert isinstance(result, VacationDaysPay), result
  return result


def refused(result: object) -> VacationPayReason:
  assert isinstance(result, VacationPayReason), result
  return result


def amounts(pay: VacationDaysPay) -> list[float]:
  return [row.amount for row in pay.rows]


class TestPricedLines:
  @pytest.mark.parametrize(
    ("line", "expected"),
    [
      ({"item_type": "vacation", "quantity": 5, "amount": 0}, True),
      ({"item_type": "vacation", "quantity": 5, "amount": None}, True),
      # The operator priced it (quantity x à-pris): paid as entered.
      ({"item_type": "vacation", "quantity": 5, "amount": 860}, False),
      ({"item_type": "vacation", "quantity": 0, "amount": 0}, False),
      ({"item_type": "vacation", "quantity": None, "amount": 0}, False),
      ({"item_type": "vacation", "quantity": 5, "amount": 0, "calculation_source": "vacation_pay"}, False),
      ({"item_type": "other", "quantity": 5, "amount": 0}, False),
    ],
  )
  def test_a_hand_entered_line_with_days_and_no_amount(self, line: dict[str, Any], expected: bool) -> None:
    assert is_days_only_vacation_line(line) is expected

  def test_sums_days_off_per_category_and_null_is_paid(self) -> None:
    lines: list[tuple[float, float, str | None]] = [
      (3, 0, None),
      (2, 0, "paid"),
      (1, 0, "extra_paid"),
      (2, 0, "saved"),
      (1.5, 0, "unpaid"),
      (4, 0, "advance"),
      # Priced by hand: not counted here.
      (9, 1000, "paid"),
    ]
    days = vacation_days_off([{"item_type": "vacation", "quantity": q, "amount": a, "vacation_category": c} for q, a, c in lines])
    assert days == VacationDaysOff(paid=5, extra_paid=1, saved=2, unpaid=1.5, advance=4)
    assert paid_like_days_off(days) == 8


class TestSammaloneregeln:
  def test_five_paid_days_at_the_statutory_rate_and_the_salary_runs_on(self) -> None:
    pay = priced(VacationDaysOff(paid=5))
    assert pay.rows == [DerivedVacationPayRow("semestertillagg", "Semestertillägg 5 dagar × 172,00 kr (0,43 % av 40 000,00 kr)", 860, is_deduction=False)]
    assert pay.rows[0].sort_order == 54
    [step] = pay.steps
    assert (step["label"], step["output"]) == ("Semestertillägg (Semesterlagen 16 a §, 0,43 %)", 860)
    assert step["input"].items() >= {"paid_days": 5, "monthly_salary": 40000, "semestertillagg_rate": 0.0043, "per_day": 172}.items()

  def test_sparade_dagar_at_a_kollektivavtal_rate(self) -> None:
    pay = priced(VacationDaysOff(saved=3), semestertillagg_rate=0.008)
    assert amounts(pay) == [960]
    assert pay.steps[0]["input"].items() >= {"saved_days_off": 3, "per_day": 320}.items()

  def test_extra_betalda_days_are_paid_days(self) -> None:
    assert amounts(priced(VacationDaysOff(paid=3, extra_paid=2))) == [860]

  def test_four_days_a_week_uses_more_than_one_paid_day_per_day_off(self) -> None:
    [row] = priced(VacationDaysOff(paid=4), monthly_salary=18000, paid_days_per_day_off=1.25).rows
    assert (row.description, row.amount) == ("Semestertillägg 5 betalda dagar (4 lediga) × 77,40 kr (0,43 % av 18 000,00 kr)", 387)

  def test_forskott_derives_nothing_and_the_breakdown_says_so(self) -> None:
    pay = priced(VacationDaysOff(advance=2))
    assert pay.rows == []
    [step] = pay.steps
    assert (step["label"], step["input"], step["output"]) == ("Förskottssemester", {"days_off": 2}, None)

  def test_obetalda_dagar_take_back_a_dagslon_each(self) -> None:
    pay = priced(VacationDaysOff(unpaid=2))
    assert pay.rows == [DerivedVacationPayRow("obetald_semester", "Obetald semester 2 dagar × 1 904,76 kr", -3809.52, is_deduction=True)]
    assert pay.rows[0].sort_order == 55

  def test_a_rate_or_a_salary_of_zero_writes_no_row(self) -> None:
    assert derive(VacationDaysOff(paid=5), semestertillagg_rate=0) == NOTHING
    assert derive(VacationDaysOff(paid=5), monthly_salary=0) == NOTHING

  def test_hourly_pay_is_refused(self) -> None:
    reason = refused(derive(VacationDaysOff(paid=3), salary_type="hourly"))
    assert "16 § andra stycket 1" in reason.sv
    assert "procentregeln" in reason.en

  def test_hourly_obetalda_dagar_deduct_nothing(self) -> None:
    assert derive(VacationDaysOff(unpaid=2), salary_type="hourly", vacation_rule="procentregeln") == NOTHING


class TestProcentregeln:
  RULE: dict[str, Any] = {"vacation_rule": "procentregeln", "procentregeln_value": KNOWN_2304}

  def test_the_avdrag_and_the_semesterlon(self) -> None:
    pay = priced(VacationDaysOff(paid=5), **self.RULE)
    assert pay.rows == [
      DerivedVacationPayRow("semesterloneavdrag", "Semesterlöneavdrag 5 dagar × 1 904,76 kr", -9523.8, is_deduction=True),
      # Semesterlön is not semesterlönegrundande (16 b § andra stycket 1).
      DerivedVacationPayRow("semesterlon", "Semesterlön 5 dagar × 2 304,00 kr (12 % av 480 000,00 kr / 25 dagar, 2025/2026)", 11520, is_deduction=False),
    ]
    assert [row.sort_order for row in pay.rows] == [52, 53]
    [step] = [s for s in pay.steps if s["label"].startswith("Semesterlön (")]
    expected = {"vacation_basis": 480000, "earned_days": 25, "earning_year": "2025/2026", "payslips": 12, "per_day": 2304}
    assert step["input"].items() >= expected.items()

  def test_sparade_dagar_use_the_same_day_value(self) -> None:
    assert amounts(priced(VacationDaysOff(saved=2), **self.RULE)) == [-3809.52, 4608]

  def test_four_days_a_week_deducts_per_day_off_and_pays_per_paid_day(self) -> None:
    pay = priced(VacationDaysOff(paid=4), **self.RULE, daily_divisor=17.33, paid_days_per_day_off=1.25)
    # 40 000 / 17,33 = 2 308,14 kr x 4 = 9 232,56 kr; 2 304 x 5 = 11 520 kr.
    assert amounts(pay) == [-9232.56, 11520]
    assert "5 betalda dagar (4 lediga)" in pay.rows[1].description

  def test_hourly_pay_gets_the_semesterlon_only(self) -> None:
    value = replace(KNOWN_2304, base=384000, per_day=1843.2)
    pay = priced(VacationDaysOff(paid=3), vacation_rule="procentregeln", salary_type="hourly", procentregeln_value=value)
    assert [(row.kind, row.amount) for row in pay.rows] == [("semesterlon", 5529.6)]

  def test_an_unknown_base_refuses_with_the_reason(self) -> None:
    reason = VacationPayReason(sv="saknas", en="missing")
    assert derive(VacationDaysOff(paid=5), vacation_rule="procentregeln", procentregeln_value=reason) == reason

  def test_forskott_derives_nothing_monthly_and_is_refused_hourly(self) -> None:
    assert priced(VacationDaysOff(advance=3), vacation_rule="procentregeln").rows == []
    refused(derive(VacationDaysOff(advance=3), vacation_rule="procentregeln", salary_type="hourly"))


class TestOtherRules:
  def test_semesterersattning_refuses_paid_days_and_deducts_obetalda(self) -> None:
    refused(derive(VacationDaysOff(paid=2), vacation_rule="semesterersattning"))
    refused(derive(VacationDaysOff(advance=2), vacation_rule="semesterersattning"))
    assert amounts(priced(VacationDaysOff(unpaid=1), vacation_rule="semesterersattning")) == [-1904.76]

  def test_none_derives_nothing_for_paid_days_and_deducts_obetalda(self) -> None:
    assert derive(VacationDaysOff(paid=5, saved=1, advance=1), vacation_rule="none") == NOTHING
    assert amounts(priced(VacationDaysOff(unpaid=1), vacation_rule="none")) == [-1904.76]


def payslip(payment_date: str, vacation_basis: float | None = 40000, status: str = "booked", run_id: str | None = None) -> ProcentregelnBasisPayslip:
  return ProcentregelnBasisPayslip(run_id or f"run-{payment_date}", payment_date, status, vacation_basis)


def monthly(first: str, count: int, vacation_basis: float = 40000) -> list[ProcentregelnBasisPayslip]:
  """One payslip on the 25th of every month from `first` (YYYY-MM) for `count` months."""
  start = int(first[:4]) * 12 + int(first[5:7]) - 1
  return [payslip(f"{n // 12}-{n % 12 + 1:02d}-25", vacation_basis) for n in range(start, start + count)]


def day_value(payslips: list[ProcentregelnBasisPayslip], **overrides: Any) -> ProcentregelnDayValue | VacationPayReason:
  statutory = {
    "payment_date": "2026-07-25",
    "basis": "statutory_apr_mar",
    "employment_start": "2019-03-01",
    "employment_end": None,
    "vacation_days_per_year": 25,
    "vacation_pay_rate": None,
    **overrides,
  }
  return procentregeln_day_value(payslips=payslips, **statutory)


def known(value: ProcentregelnDayValue | VacationPayReason) -> ProcentregelnDayValue:
  assert isinstance(value, ProcentregelnDayValue), value
  return value


class TestProcentregelnDayValue:
  """The base year (16 b §, 7 §, 22 §)."""

  def test_statutory_basis_twelve_payslips_april_to_march(self) -> None:
    assert day_value(monthly("2025-04", 12)) == KNOWN_2304

  def test_reads_only_the_base_year(self) -> None:
    value = known(day_value([payslip("2025-03-25", 99999), *monthly("2025-04", 12), payslip("2026-04-25", 99999)]))
    assert (value.base, value.payslips) == (480000, 12)

  def test_thirty_days_and_a_kollektivavtal_rate(self) -> None:
    # 14,4 % x 480 000 / 30 = 2 304,00 kr: the extra 0,48 percentage points per day keep the day value.
    thirty = known(day_value(monthly("2025-04", 12), vacation_days_per_year=30))
    assert (thirty.rate, thirty.earned_days, thirty.per_day) == (0.144, 30, 2304)
    agreed = known(day_value(monthly("2025-04", 12), vacation_pay_rate=0.13))
    assert (agreed.rate, agreed.per_day) == (0.13, 2496)

  def test_a_first_year_earns_its_share_of_the_days_rounded_up(self) -> None:
    # 25 x 182 / 365 rounded up = 13 days; 12 % x 240 000 / 13.
    value = known(day_value(monthly("2025-10", 6), employment_start="2025-10-01"))
    assert (value.base, value.earned_days, value.per_day) == (240000, 13, 2215.38)

  def test_hired_after_the_base_year_is_refused(self) -> None:
    reason = refused(day_value([], employment_start="2026-05-01"))
    assert "inga betalda semesterdagar är intjänade under intjänandeåret 2025/2026" in reason.sv
    assert "obetalda eller förskott" in reason.sv

  def test_missing_months_are_named_and_nothing_is_guessed(self) -> None:
    reason = refused(day_value(monthly("2025-09", 7)))
    assert "Fortknox saknar godkända lönebesked för 5 månader mellan 2025-04 och 2025-08" in reason.sv
    assert "Ange semesterlönen själv på semesterraden" in reason.sv
    assert "no approved, paid or booked payslip for 5 months between 2025-04 and 2025-08" in reason.en

  def test_a_few_missing_months_are_listed_one_by_one(self) -> None:
    assert "för 2026-01, 2026-02, 2026-03." in refused(day_value(monthly("2025-04", 9))).sv

  def test_a_review_payslip_is_not_due_and_a_corrected_one_is_replaced_by_its_correction(self) -> None:
    payslips = monthly("2025-04", 12)
    payslips[5] = payslip("2025-09-25", status="review")
    refused(day_value(payslips))
    payslips[5] = payslip("2025-09-25", status="corrected")
    payslips.append(payslip("2025-09-28", 38000, run_id="run-correction"))
    assert known(day_value(payslips)).base == 478000

  def test_a_month_calculated_under_another_rule_is_refused(self) -> None:
    payslips = [payslip("2025-04-25", None), *monthly("2025-05", 11)]
    assert "lönebeskeden för 2025-04 beräknades inte enligt procentregeln" in refused(day_value(payslips)).sv

  def test_calendar_basis_the_previous_calendar_year(self) -> None:
    value = day_value(monthly("2025-01", 12), basis="calendar")
    assert value == replace(KNOWN_2304, year_start="2025-01-01", year_label="2025")

  def test_calendar_basis_hired_during_that_year_is_refused(self) -> None:
    reason = refused(day_value(monthly("2025-06", 7), basis="calendar", employment_start="2025-06-01"))
    assert "inte anställd hela året" in reason.sv


class TestBasisFromBreakdown:
  def test_reads_the_procentregeln_accrual_step_only(self) -> None:
    accrual = {"label": "Semesteravsättning (procentregeln 12 %)", "input": {"vacation_basis": 30476.2, "rate": 0.12}, "output": 3657.14}
    assert procentregeln_basis_from_breakdown({"steps": [{"label": "Grundlön", "input": {}, "output": 40000}, accrual]}) == 30476.2
    other = {"label": "Semesteravsättning (sammalöneregeln, tillägg 0,43 %)", "input": {"monthly_base": 40000}, "output": 358.33}
    assert procentregeln_basis_from_breakdown({"steps": [other]}) is None
    assert procentregeln_basis_from_breakdown(None) is None
