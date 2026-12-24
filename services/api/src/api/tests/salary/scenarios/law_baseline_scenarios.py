"""Area a of the payroll scenario catalogue, the law baseline (port of Accounted's
src/lib/salary/__tests__/scenarios/law-baseline.scenarios.ts).

Companies without a kollektivavtal (almost all of them) are paid by these rules, so every scenario here runs against the
engine today. A scenario whose source the engine does not follow is kept with status engine-bug and a note, never
adjusted to the engine.
"""

import math
from collections.abc import Sequence
from dataclasses import dataclass, replace
from typing import Any, Literal

from api.common.js_json import js_number
from api.money import round_ore_double
from api.salary.vacation_days_pay import ProcentregelnBasisPayslip, VacationDaysOff
from api.tests.salary.scenarios.catalogue import SRC, Anchor, Scenario, SourceRef, at
from api.tests.salary.scenarios.formulas import (
  Y2026,
  add_days,
  avgift_rate,
  avgift_tier_2026,
  avgifter,
  calendar_days,
  dagslon,
  dates_between,
  kalenderdagslon,
  karensavdrag_hourly,
  karensavdrag_monthly,
  one_off_tax,
  table_tax,
  timlon_annual,
  weekdays_between,
)
from api.tests.salary.scenarios.harness import (
  AbsenceInputs,
  EmployeeSpec,
  PayPeriod,
  PayslipExpected,
  PayslipInputs,
  VacationInputs,
  absence_days,
  benefit_line,
  net_deduction_line,
  sick_day,
  wage_line,
)


@dataclass(frozen=True, slots=True, kw_only=True)
class ProcentregelnDayValueInputs:
  payment_date: str
  vacation_days_per_year: float
  vacation_pay_rate: float | None
  employment_start: str
  payslips: Sequence[ProcentregelnBasisPayslip]


@dataclass(frozen=True, slots=True)
class ProcentregelnDayValueExpected:
  per_day: float


@dataclass(frozen=True, slots=True)
class DeclaredAvgifterInputs:
  rows: Sequence[dict[str, Any]]


@dataclass(frozen=True, slots=True)
class DeclaredAvgifterExpected:
  total_underlag: float
  total_amount: float


type LawScenario = (
  Scenario[PayslipInputs, PayslipExpected]
  | Scenario[ProcentregelnDayValueInputs, ProcentregelnDayValueExpected]
  | Scenario[DeclaredAvgifterInputs, DeclaredAvgifterExpected]
)


# Fixtures

# October 2026: Mon-Fri only, no weekday public holiday (Alla helgons dag is Saturday 31 October).
OCT = PayPeriod("2026-10-01", "2026-10-31", "2026-10-23")
MARCH = PayPeriod("2026-03-01", "2026-03-31", "2026-03-25")

# Tjänsteman, 40 000 kr, full time, born 1985, tax table 33 column 1, procentregeln 25 days.
ANNA = EmployeeSpec(
  salary_type="monthly",
  monthly_salary=40000,
  personnummer="198504120000",
  tax_table=33,
  tax_column=1,
  vacation_rule="procentregeln",
  employment_start="2019-03-01",
)

# Same shape at 36 000 kr: the sick, VAB and parental scenarios.
BERTIL = replace(ANNA, monthly_salary=36000, personnummer="198811020000")


def earning_year_2025(monthly_bases: Sequence[float]) -> list[ProcentregelnBasisPayslip]:
  """The earning year 2025 under the calendar basis: twelve booked payslips with a procentregeln base."""
  return [ProcentregelnBasisPayslip(f"run-2025-{n:02d}", f"2025-{n:02d}-25", "booked", basis) for n, basis in enumerate(monthly_bases, 1)]


@dataclass(frozen=True, slots=True)
class OneOff:
  amount: float
  percent: float
  rounding: Literal["truncate", "nearest"] = "truncate"


def totals(
  employee: EmployeeSpec,
  gross: float,
  *,
  vacation_accrual: float,
  payment_date: str = OCT.payment_date,
  benefits: float = 0,
  one_off: OneOff | None = None,
  net_deductions: float = 0,
  skip_accrual_avgifter: bool = False,
  **rows: Any,
) -> PayslipExpected:
  """Gross-to-net expectation for one payslip (processing order: SKILL.md gross-to-net). skip_accrual_avgifter leaves out
  the accrual avgifter (youth: the provision rate is the payment year's, not asserted here); `rows` are the scenario's
  own absence, vacation and flag figures."""
  tier = avgift_tier_2026(int(employee.personnummer[:4]), payment_date)
  taxable = round_ore_double(gross + benefits)
  regular = round_ore_double(taxable - one_off.amount) if one_off else taxable
  if employee.tax_table is None:
    raise ValueError("scenario needs a tax table")
  tax = table_tax(employee.tax_table, employee.tax_column, regular) + (one_off_tax(one_off.amount, one_off.percent, one_off.rounding) if one_off else 0)
  return PayslipExpected(
    gross_salary=gross,
    benefit_values=benefits,
    taxable_income=taxable,
    tax_withheld=tax,
    net_salary=round_ore_double(gross - tax - net_deductions),
    avgifter_rate=avgift_rate(tier),
    avgifter_amount=avgifter(taxable, tier),
    vacation_accrual=vacation_accrual,
    vacation_accrual_avgifter=None if skip_accrual_avgifter else round_ore_double(vacation_accrual * avgift_rate(tier)),
    **rows,
  )


def procent(basis: float, rate: float = Y2026.procentregeln) -> float:
  return round_ore_double(basis * rate)


def sick_day_index(first: str, day: str) -> int:
  """Calendar day number inside a sjuklöneperiod that started on `first` (day 1 = first)."""
  return len(dates_between(first, day))


# Shared sick-pay figures for BERTIL (36 000 kr, 40 h, 5 days).
D36 = dagslon(36000)
KARENS36 = karensavdrag_monthly(36000)
FULL_ACCRUAL36 = procent(36000)


def sick_net_deduction(n: int) -> float:
  """Lost pay minus 80 % sjuklön for n scheduled days, dagslön convention."""
  return round_ore_double(round_ore_double(n * D36) - round_ore_double(D36 * Y2026.sjuklon_rate * n))


SICK_SOURCES = (SRC.sick_karens, SRC.sick_one_per_period, SRC.sick_day2to14, SRC.conv_daily_divisor)


def _payslip(
  id_: str,
  title: str,
  inputs: PayslipInputs,
  expected: PayslipExpected,
  formula: str,
  sources: Sequence[SourceRef],
  *,
  note: str | None = None,
  anchors: Sequence[Anchor] = (),
) -> LawScenario:
  return Scenario(
    id=id_,
    title=title,
    area="law-baseline",
    status="runnable",
    kind="payslip",
    inputs=inputs,
    expected=expected,
    formula=formula,
    sources=sources,
    note=note,
    anchors=anchors,
  )


def _bertil(absence: AbsenceInputs, **policy: str) -> PayslipInputs:
  return PayslipInputs(employee=BERTIL, period=OCT, policy=policy, absence=absence)


# Scenarios


def _full_and_partial_months() -> list[LawScenario]:
  start = "2026-10-12"
  employee = replace(ANNA, employment_start=start)
  employed = len(weekdays_between(start, OCT.end))
  in_month = len(weekdays_between(OCT.start, OCT.end))
  base = round_ore_double((40000 * employed) / in_month)
  calendar = calendar_days(start, OCT.end)
  base_cal = round_ore_double(kalenderdagslon(40000) * calendar)
  return [
    _payslip(
      "LB-01",
      "Full month, monthly tjänsteman, procentregeln",
      PayslipInputs(employee=ANNA, period=OCT),
      totals(ANNA, 40000, vacation_accrual=procent(40000)),
      "Bruttolön = månadslön. Skatt = SKV 434 table 33 column 1 at the gross. Avgifter = 31,42 % of the gross. "
      + "Semesteravsättning = 12 % of the semesterlönegrundande pay; avgifter on it at 31,42 %.",
      [SRC.avgifter_total, SRC.skv434, SRC.tax_table_lookup, SRC.seml16b, SRC.vac_procent, SRC.vac_accrual],
    ),
    _payslip(
      "LB-02",
      "Partial month: employment starts 12 October, partial_month = workdays",
      PayslipInputs(employee=employee, period=OCT),
      totals(employee, base, vacation_accrual=procent(base)),
      f"Grundlön = månadslön × Mon-Fri days employed ({employed}) / Mon-Fri days in October ({in_month}), rounded to öre.",
      [SRC.conv_partial_workdays, SRC.seml16b],
    ),
    _payslip(
      "LB-03",
      "Partial month: employment starts 12 October, partial_month = annual_calendar_days",
      PayslipInputs(employee=employee, period=OCT, policy={"partial_month": "annual_calendar_days"}),
      totals(employee, base_cal, vacation_accrual=procent(base_cal)),
      f"Grundlön = (månadslön × 12 / 365, rounded to öre) × calendar days employed ({calendar}).",
      [SRC.conv_partial_calendar, SRC.seml16b],
    ),
  ]


def _sick_three_days_and_the_karens_anchor() -> list[LawScenario]:
  absence = AbsenceInputs(period_days=[sick_day(d) for d in ("2026-10-06", "2026-10-07", "2026-10-08")])
  row214 = sick_net_deduction(3)
  hourly = timlon_annual(36000, 40)
  sick_hourly = round_ore_double(hourly * Y2026.sjuklon_rate)
  row214_hourly = round_ore_double(round_ore_double(hourly * 24) - round_ore_double(sick_hourly * 24))

  employee = replace(BERTIL, monthly_salary=30000)
  d = dagslon(30000)
  karens = karensavdrag_monthly(30000)
  anchor_row214 = round_ore_double(d - round_ore_double(d * Y2026.sjuklon_rate))
  return [
    _payslip(
      "LB-04",
      "Sick Tuesday to Thursday, karensavdrag, sick_rate = daily_divisor",
      _bertil(absence),
      totals(
        BERTIL,
        round_ore_double(36000 - row214 - KARENS36),
        vacation_accrual=FULL_ACCRUAL36,
        absence_rows={"sick_day2_14": -row214, "sick_karens": -KARENS36},
        fk_reporting=False,
        lakarintyg=False,
      ),
      "Avdrag = 3 × dagslön (månadslön / 21) less sjuklön 80 % of it, plus one karensavdrag = 20 % × 80 % × månadslön × 12 / 52. "
      + "Sick days are semesterlönegrundande, so the procentregeln base keeps the full månadslön.",
      [*SICK_SOURCES, SRC.seml17, SRC.seml16b3],
    ),
    _payslip(
      "LB-05",
      "Sick Tuesday to Thursday, karensavdrag, sick_rate = annual_hourly",
      _bertil(absence, sick_rate="annual_hourly"),
      totals(
        BERTIL,
        round_ore_double(36000 - row214_hourly - KARENS36),
        vacation_accrual=FULL_ACCRUAL36,
        absence_rows={"sick_day2_14": -row214_hourly, "sick_karens": -KARENS36},
      ),
      "Timlön = månadslön × 12 / (52 × 40), rounded to öre; sjuklön per timme = 80 % of it, rounded to öre. "
      + "Avdrag = 24 h × timlön less 24 h × sjuklön per timme, plus the same karensavdrag as LB-04.",
      [SRC.conv_sick_annual_hourly, SRC.sick_karens, SRC.sick_day2to14],
    ),
    _payslip(
      "LB-06",
      "Karensavdrag for 30 000 kr matches the published example (about 1 108 kr)",
      PayslipInputs(employee=employee, period=OCT, absence=AbsenceInputs(period_days=[sick_day("2026-10-06")])),
      totals(
        employee,
        round_ore_double(30000 - anchor_row214 - karens),
        vacation_accrual=procent(30000),
        absence_rows={"sick_day2_14": -anchor_row214, "sick_karens": -karens},
      ),
      "Karensavdrag = 30 000 × 12 / 52 × 80 % × 20 %. One sick day: the karensavdrag is smaller than that day's sjuklön, so it is taken in full.",
      [SRC.sick_karens],
      anchors=[Anchor("sick-pay.md: karensavdrag ≈ 1 108 kr at 30 000 kr", karens, 1108, 0.5)],
    ),
  ]


def _sickness_crossing_day_15() -> list[LawScenario]:
  first = "2026-09-21"
  period_dates = weekdays_between("2026-10-01", "2026-10-16")
  absence = AbsenceInputs(period_days=[sick_day(d) for d in period_dates], lookback_sick_days=[sick_day(d) for d in weekdays_between(first, "2026-09-30")])
  sjuklon_dates = [d for d in period_dates if sick_day_index(first, d) <= 14]
  fk_dates = [d for d in period_dates if sick_day_index(first, d) >= 15]
  row214 = sick_net_deduction(len(sjuklon_dates))
  row15 = round_ore_double(len(fk_dates) * D36)
  fk_calendar = calendar_days(fk_dates[0], fk_dates[-1])
  row15_cal = round_ore_double(kalenderdagslon(36000) * fk_calendar)
  return [
    _payslip(
      "LB-07",
      "Sickness from 21 September crosses day 15 in October, long_leave = workdays",
      _bertil(absence),
      totals(
        BERTIL,
        round_ore_double(36000 - row214 - row15),
        vacation_accrual=FULL_ACCRUAL36,
        absence_rows={"sick_day2_14": -row214, "sick_day15_plus": -row15},
        fk_reporting=True,
        lakarintyg=True,
      ),
      f"Days 1-14 of the sjuklöneperiod (from {first}) get 80 % sjuklön: {len(sjuklon_dates)} October weekdays. "
      + f"From day 15 ({add_days(first, 14)}) Försäkringskassan pays and the employer deducts a full dagslön: {len(fk_dates)} weekdays. "
      + "The karensavdrag was taken in September and is not repeated. Day 8+ needs läkarintyg; day 15+ is reported to Försäkringskassan.",
      [SRC.sick_day2to14, SRC.sick_one_per_period, SRC.sick_lakarintyg, SRC.sick_day15, SRC.conv_daily_divisor],
    ),
    _payslip(
      "LB-08",
      "Sickness crossing day 15, long_leave = calendar_after_five_workdays (day 15+ per calendar day)",
      _bertil(absence, long_leave="calendar_after_five_workdays"),
      totals(
        BERTIL,
        round_ore_double(36000 - row214 - row15_cal),
        vacation_accrual=FULL_ACCRUAL36,
        absence_rows={"sick_day2_14": -row214, "sick_day15_plus": -row15_cal},
        fk_reporting=True,
      ),
      f"Day 15+ deducts (månadslön × 12 / 365, rounded to öre) per calendar day, weekends included: {fk_calendar} days.",
      [SRC.conv_long_leave_calendar, SRC.sick_day15],
    ),
  ]


def _aterinsjuknande_and_hogriskskydd() -> list[LawScenario]:
  row214 = sick_net_deduction(2)
  karens_each = min(KARENS36, round_ore_double(D36 * Y2026.sjuklon_rate))

  first_spell = weekdays_between("2026-10-05", "2026-10-14")
  second_spell = weekdays_between("2026-10-19", "2026-10-23")
  # Sick calendar days already used by the first spell (weekend inside it included).
  used = calendar_days("2026-10-05", "2026-10-14")
  remaining = 14 - used
  second_sjuklon = [d for d in second_spell if sick_day_index("2026-10-19", d) <= remaining]
  second_fk = [d for d in second_spell if sick_day_index("2026-10-19", d) > remaining]
  continued214 = sick_net_deduction(len(first_spell) + len(second_sjuklon))
  row15 = round_ore_double(len(second_fk) * D36)

  earlier = (
    "2026-01-13",
    "2026-01-27",
    "2026-02-10",
    "2026-02-24",
    "2026-03-10",
    "2026-03-24",
    "2026-04-07",
    "2026-04-21",
    "2026-05-05",
    "2026-05-19",
  )
  one_day214 = sick_net_deduction(1)
  return [
    _payslip(
      "LB-09",
      "Sick again within five calendar days: one sjuklöneperiod, one karensavdrag",
      _bertil(AbsenceInputs(period_days=[sick_day("2026-10-06"), sick_day("2026-10-09")])),
      totals(
        BERTIL,
        round_ore_double(36000 - row214 - KARENS36),
        vacation_accrual=FULL_ACCRUAL36,
        absence_rows={"sick_day2_14": -row214, "sick_karens": -KARENS36},
      ),
      "Sick 6 October, well 7-8, sick 9 October (3 days after): the same sjuklöneperiod continues, so one karensavdrag only.",
      [SRC.sick_aterinsjuknande, SRC.sick_one_per_period],
    ),
    _payslip(
      "LB-10",
      "Sick again after more than five calendar days: two sjuklöneperioder, two karensavdrag",
      _bertil(AbsenceInputs(period_days=[sick_day("2026-10-06"), sick_day("2026-10-13")])),
      totals(
        BERTIL,
        round_ore_double(36000 - row214 - 2 * karens_each),
        vacation_accrual=FULL_ACCRUAL36,
        absence_rows={"sick_day2_14": -row214, "sick_karens": -round_ore_double(2 * karens_each)},
      ),
      "Sick 6 October and again 13 October (7 days after): a new sjuklöneperiod with its own karensavdrag, each capped at that period's sjuklön.",
      [SRC.sick_aterinsjuknande, SRC.sick_one_per_period, SRC.sick_karens],
    ),
    _payslip(
      "LB-11",
      "Återinsjuknande: the continued sjuklöneperiod counts sick days, not the healthy days in between",
      _bertil(AbsenceInputs(period_days=[sick_day(d) for d in (*first_spell, *second_spell)])),
      totals(
        BERTIL,
        round_ore_double(36000 - continued214 - KARENS36 - row15),
        vacation_accrual=FULL_ACCRUAL36,
        absence_rows={"sick_day2_14": -continued214, "sick_karens": -KARENS36, "sick_day15_plus": -row15},
      ),
      f"First spell 5-14 October uses {used} sick calendar days. Well 15-18 October. Sick again 19 October (5 days after): "
      + f"a continuation, so {remaining} days of the sjuklöneperiod remain (19-{18 + remaining} October at 80 %) and only "
      + f"{len(second_fk)} day (23 October) is day 15. One karensavdrag.",
      [
        SRC.sick_aterinsjuknande,
        at(SRC.sick_day2to14, at="3-5"),
        SourceRef(
          "statute",
          "Lag (1991:1047) om sjuklön 7 §",
          quote="the new sick period is a continuation of the earlier sjuklöneperiod (återinsjuknande within five calendar days)",
        ),
      ],
      note="Was an engine bug: the engine numbered sick rows by calendar days elapsed since 5 October, so the healthy days 15-18 October "
      + "consumed sjuklöneperiod days. Fixed: derive-absence-line-items.ts numbers the 14 days over sick spells only.",
    ),
    _payslip(
      "LB-12",
      "Allmänt högriskskydd: the 11th sjuklöneperiod in twelve months has no karensavdrag",
      _bertil(AbsenceInputs(period_days=[sick_day("2026-10-06")], lookback_sick_days=[sick_day(d) for d in earlier])),
      totals(BERTIL, round_ore_double(36000 - one_day214), vacation_accrual=FULL_ACCRUAL36, absence_rows={"sick_day2_14": -one_day214}),
      "Ten single-day sjuklöneperioder January to May 2026 each took a karensavdrag; "
      + "the one on 6 October is the 11th within twelve months, so no karensavdrag.",
      [SRC.sick_one_per_period],
    ),
  ]


def _vab_and_parental_leave() -> list[LawScenario]:
  vab = absence_days("vab", ["2026-10-06", "2026-10-07"])
  deduction = round_ore_double(2 * D36)
  past_cap = round_ore_double(1 * D36)
  dates = weekdays_between("2026-10-05", "2026-10-16")
  parental = AbsenceInputs(period_days=absence_days("parental", dates))
  workday_deduction = round_ore_double(len(dates) * D36)
  calendar = calendar_days(dates[0], dates[-1])
  calendar_deduction = round_ore_double(kalenderdagslon(36000) * calendar)
  return [
    _payslip(
      "LB-13",
      "VAB two days within the 120-day cap: deducted, semesterlönegrundande",
      _bertil(AbsenceInputs(period_days=vab, vab_days_ytd=10)),
      totals(BERTIL, round_ore_double(36000 - deduction), vacation_accrual=FULL_ACCRUAL36, absence_rows={"vab": -deduction}),
      "Avdrag = 2 × dagslön. VAB within 120 days per intjänandeår is semesterlönegrundande: the procentregeln base keeps the full månadslön.",
      [SRC.seml17a1, SRC.seml16b2, SRC.seml16b3, SRC.conv_daily_divisor],
    ),
    _payslip(
      "LB-14",
      "VAB days 120 and 121: the day past the cap lowers the procentregeln base",
      _bertil(AbsenceInputs(period_days=vab, vab_days_ytd=119)),
      totals(BERTIL, round_ore_double(36000 - deduction), vacation_accrual=procent(36000 - past_cap), absence_rows={"vab": -deduction}),
      "Day 120 is semesterlönegrundande, day 121 is not: semesterunderlag = månadslön \u2212 1 dagslön, accrual 12 % of that.",
      [SRC.seml17a1, SRC.seml16b, SRC.seml16b2],
    ),
    _payslip(
      "LB-15",
      "Föräldraledighet 5-16 October, long_leave = workdays",
      _bertil(parental),
      totals(BERTIL, round_ore_double(36000 - workday_deduction), vacation_accrual=FULL_ACCRUAL36, absence_rows={"parental_leave": -workday_deduction}),
      f"Avdrag = {len(dates)} weekdays × dagslön. Within 120 days per child it is semesterlönegrundande, so the base keeps the full månadslön.",
      [SRC.seml17a3, SRC.seml16b3, SRC.conv_daily_divisor],
    ),
    _payslip(
      "LB-16",
      "Föräldraledighet 5-16 October, long_leave = calendar_after_five_workdays",
      _bertil(parental, long_leave="calendar_after_five_workdays"),
      totals(BERTIL, round_ore_double(36000 - calendar_deduction), vacation_accrual=FULL_ACCRUAL36, absence_rows={"parental_leave": -calendar_deduction}),
      f"More than five working days: avdrag per calendar day, weekend included, {calendar} × (månadslön × 12 / 365).",
      [SRC.conv_long_leave_calendar, SRC.seml17a3],
    ),
  ]


def _vacation_sammaloneregeln(id_: str, rate: float) -> LawScenario:
  employee = replace(ANNA, vacation_rule="sammaloneregeln", semestertillagg_rate=rate)
  tillagg = round_ore_double(5 * round_ore_double(40000 * rate))
  percent = js_number(rate * 100)
  return _payslip(
    id_,
    f"Five vacation days under sammalöneregeln, semestertillägg {percent} %",
    PayslipInputs(employee=employee, period=OCT, vacation=VacationInputs(days=VacationDaysOff(paid=5))),
    totals(
      employee,
      round_ore_double(40000 + tillagg),
      vacation_accrual=round_ore_double(40000 * rate * (25 / 12)),
      vacation_rows={"semestertillagg": tillagg},
    ),
    f"The månadslön runs on; semestertillägg = 5 betalda dagar × {percent} % × månadslön. "
    + f"The month's accrual is the earned share of the tillägg: månadslön × {percent} % × 25 / 12.",
    [SRC.seml16a1, SRC.seml16a, SRC.vac_sammalon, SRC.conv_sammalone_accrual],
  )


def _vacation_procentregeln(id_: str, rate: float | None) -> LawScenario:
  effective = Y2026.procentregeln if rate is None else rate
  employee = replace(ANNA, vacation_pay_rate=rate)
  per_day = round_ore_double((effective * (12 * 40000)) / 25)
  semesterlon = round_ore_double(per_day * 5)
  avdrag = round_ore_double(dagslon(40000) * 5)
  percent = js_number(effective * 100)
  return _payslip(
    id_,
    f"Five vacation days under procentregeln at {percent} %",
    PayslipInputs(
      employee=employee, period=OCT, vacation=VacationInputs(days=VacationDaysOff(paid=5), basis="calendar", basis_payslips=earning_year_2025([40000] * 12))
    ),
    totals(
      employee,
      round_ore_double(40000 - avdrag + semesterlon),
      vacation_accrual=procent(40000 - avdrag, effective),
      vacation_rows={"semesterloneavdrag": -avdrag, "semesterlon": semesterlon},
    ),
    f"Semesterlön per day = {percent} % × earning-year pay (12 × 40 000) / 25 earned days; 5 days paid. "
    + "The salary for the 5 days is deducted (5 × dagslön). Semesterlön is not semesterlönegrundande, so the month's accrual is on the worked pay only.",
    [SRC.seml16b, SRC.seml16b2, SRC.seml7, SRC.vac_procent, SRC.conv_vacation_deduction],
  )


def _fortnox_day_values() -> list[LawScenario]:
  """The Fortnox procentregeln anchor at 25 days, and the same anchor at a 30-day entitlement (LB-35 sits here in
  reading order)."""
  bases = [*[8000] * 10, 10000, 10000]
  total = sum(bases)
  rate30 = Y2026.procentregeln + 5 * 0.0048
  day25 = round_ore_double((total * Y2026.procentregeln) / 25)
  day30 = round_ore_double((total * rate30) / 30)

  def inputs(days: float) -> ProcentregelnDayValueInputs:
    return ProcentregelnDayValueInputs(
      payment_date="2026-06-25",
      vacation_days_per_year=days,
      vacation_pay_rate=None,
      employment_start="2019-03-01",
      payslips=earning_year_2025(bases),
    )

  return [
    Scenario(
      id="LB-21",
      title="Procentregeln day value: 100 000 kr earned at 12 % over 25 days is 480 kr (Fortnox example)",
      area="law-baseline",
      status="runnable",
      kind="procentregeln-day-value",
      inputs=inputs(25),
      expected=ProcentregelnDayValueExpected(day25),
      formula="Day value = 12 % × semesterlönegrundande pay of the earning year / paid days earned.",
      sources=[SRC.seml16b, SRC.seml7, SRC.fortnox_procent],
      anchors=[Anchor("Fortnox: (100 000 × 12 %) / 25 = 480 kr per day", day25, 480, 0)],
    ),
    Scenario(
      id="LB-35",
      title="Procentregeln at 30 days: 14,4 % over 30 days gives the same 480 kr day (Fortnox example)",
      area="law-baseline",
      status="runnable",
      kind="procentregeln-day-value",
      inputs=inputs(30),
      expected=ProcentregelnDayValueExpected(day30),
      formula="Beyond 25 days the rate rises 0,48 percentage points per extra day: 30 days = 12 % + 5 × 0,48 % = 14,4 %; day value = 14,4 % × pay / 30.",
      sources=[
        SRC.seml16b,
        at(SRC.vac_procent, at="11", quote="For entitlements beyond 25 days, add 0.48 percentage points per extra day (e.g., 30 days = 14.4%)."),
        SRC.fortnox_procent,
      ],
      anchors=[Anchor("Fortnox: (100 000 × 14,4 %) / 30 = 480 kr per day", day30, 480, 0)],
    ),
  ]


def _termination() -> LawScenario:
  end = "2026-10-15"
  employee = replace(ANNA, employment_end=end)
  base = round_ore_double((40000 * len(weekdays_between(OCT.start, end))) / len(weekdays_between(OCT.start, OCT.end)))
  day_value = round_ore_double((Y2026.procentregeln * 12 * 40000) / 25)
  ersattning = round_ore_double(6 * day_value)
  return _payslip(
    "LB-22",
    "Termination 15 October: six untaken days paid as semesterersättning with engångsskatt 33 %",
    # Flagged semestergrundande on purpose, as an operator might: the law keeps it out regardless.
    PayslipInputs(employee=employee, period=OCT, lines=[wage_line("semesterersattning", ersattning, 33)]),
    totals(employee, round_ore_double(base + ersattning), one_off=OneOff(ersattning, 33), vacation_accrual=procent(base)),
    "Grundlön prorated to 15 October (workdays). Semesterersättning = 6 days × (12 % × 12 × 40 000 / 25), taxed as engångsbelopp "
    + "at 33 % with öre dropped; the rest by the table. Semesterersättning is semesterlön, so it is not in the semesterunderlag.",
    [SRC.seml28, SRC.seml29, SRC.seml16b2, SRC.vac_saved, SRC.sfl11, SRC.sff22, SRC.conv_partial_workdays],
  )


def _part_time_and_hourly() -> list[LawScenario]:
  employee = replace(ANNA, employment_degree=80, hours_per_week=32)
  base = round_ore_double(40000 * 0.8)
  four_days = replace(employee, workdays_per_week=4, vacation_rule="sammaloneregeln")
  days_off_per_year = math.ceil((25 * 4) / 5)
  paid_days = 5 * (25 / days_off_per_year)
  tillagg = round_ore_double(paid_days * round_ore_double(base * Y2026.sammalone_tillagg))

  hourly = replace(ANNA, salary_type="hourly", monthly_salary=0, hourly_rate=185, hours_worked=152, personnummer="199002140000")
  worked = round_ore_double(185 * 152)
  sjuklon = round_ore_double(185 * Y2026.sjuklon_rate * 16)
  karens = karensavdrag_hourly(185, 40)
  return [
    _payslip(
      "LB-23",
      "Part time 80 %: grundlön, avgifter and accrual on the degree-adjusted pay",
      PayslipInputs(employee=employee, period=OCT),
      totals(employee, base, vacation_accrual=procent(base)),
      "Grundlön = full-time månadslön × 80 %; avgifter 31,42 % and accrual 12 % of that.",
      [SRC.avgifter_total, SRC.seml16b],
    ),
    _payslip(
      "LB-24",
      "Four-day week: five days off use 6,25 paid days of semestertillägg",
      PayslipInputs(employee=four_days, period=OCT, vacation=VacationInputs(days=VacationDaysOff(paid=5))),
      totals(
        four_days,
        round_ore_double(base + tillagg),
        vacation_accrual=round_ore_double(base * Y2026.sammalone_tillagg * (25 / 12)),
        vacation_rows={"semestertillagg": tillagg},
      ),
      f"25 paid days are {days_off_per_year} days off at four days a week (25 × 4 / 5, rounded up); each day off uses 25 / {days_off_per_year} paid days. "
      + "Semestertillägg = paid days × 0,43 % × månadslön at 80 %.",
      [SRC.vac_short_week, SRC.seml12a, SRC.seml16a],
    ),
    _payslip(
      "LB-25",
      "Hourly employee: 152 h worked, two 8 h sick days, procentregeln",
      PayslipInputs(employee=hourly, period=OCT, absence=AbsenceInputs(period_days=[sick_day("2026-10-06"), sick_day("2026-10-07")])),
      totals(
        hourly,
        round_ore_double(worked + sjuklon - karens),
        vacation_accrual=procent(round_ore_double(worked + 185 * 16)),
        absence_rows={"sick_day2_14": sjuklon, "sick_karens": -karens},
      ),
      "Timlön × worked hours, plus sjuklön 80 % × timlön × 16 lost hours, less one karensavdrag = 20 % × 80 % × timlön × 40 h. "
      + "The procentregeln base gets timlön × the 16 sick hours instead of the sjuklön (16 b § tredje stycket).",
      [SRC.sick_day2to14, SRC.sick_karens, SRC.seml16b2, SRC.seml16b3, SRC.seml17],
    ),
  ]


def _avgifter_age_tiers() -> list[LawScenario]:
  reduced = replace(ANNA, monthly_salary=30000, personnummer="195805120000", tax_column=3)
  standard = replace(ANNA, monthly_salary=30000, personnummer="195912310000")
  youth = replace(ANNA, monthly_salary=30000, personnummer="200502010000")
  accrual = procent(30000)
  return [
    _payslip(
      "LB-26",
      "Born 1958: 67 at the start of 2026, avgifter 10,21 % (ålderspensionsavgift only)",
      PayslipInputs(employee=reduced, period=OCT),
      totals(reduced, 30000, vacation_accrual=accrual),
      "Avgifter = 10,21 % of the gross, and 10,21 % on the vacation accrual. Tax table 33 column 3 (worker past the pension age).",
      [SRC.avgifter_reduced, SRC.vac_accrual, SRC.tax_columns],
    ),
    _payslip(
      "LB-27",
      "Born 31 December 1959: 66 at the start of 2026, full avgifter 31,42 %",
      PayslipInputs(employee=standard, period=OCT),
      totals(standard, 30000, vacation_accrual=accrual),
      "The reduced rate needs 67 at årets ingång (born 1958 or earlier for 2026); born 1959 pays 31,42 %.",
      [SRC.avgifter_reduced, SRC.avgifter_total],
    ),
    _payslip(
      "LB-28",
      "Born 2005, paid October 2026: 20,81 % up to 25 000 kr, 31,42 % above",
      PayslipInputs(employee=youth, period=OCT),
      totals(youth, 30000, vacation_accrual=accrual, skip_accrual_avgifter=True),
      "Avgifter = 25 000 × 20,81 % + (30 000 \u2212 25 000) × 31,42 %.",
      [SRC.avgifter_youth],
    ),
    _payslip(
      "LB-29",
      "Born 2005, paid March 2026: the youth rate starts in April, so 31,42 %",
      PayslipInputs(employee=youth, period=MARCH),
      totals(youth, 30000, payment_date=MARCH.payment_date, vacation_accrual=accrual),
      "The temporary reduction runs 1 April 2026 to 30 September 2027; a March payment pays the full 31,42 %.",
      [SRC.avgifter_youth],
    ),
  ]


def _one_off_tax_rounding(id_: str, rounding: Literal["truncate", "nearest"]) -> LawScenario:
  bonus = 12345.67
  convention = "with öre dropped (statutory)" if rounding == "truncate" else "to the nearest krona (compatibility convention)"
  return _payslip(
    id_,
    f"Bonus 12 345,67 kr with engångsskatt 34 %, one_off_tax_rounding = {rounding}",
    PayslipInputs(employee=ANNA, period=OCT, policy={"one_off_tax_rounding": rounding}, lines=[wage_line("bonus", bonus, 34)]),
    totals(ANNA, round_ore_double(40000 + bonus), one_off=OneOff(bonus, 34, rounding), vacation_accrual=procent(40000 + bonus)),
    f"Table tax on the månadslön only; engångsskatt = bonus × 34 % {convention}. The bonus is förfallen lön, so it is in the procentregeln base.",
    [SRC.sfl11, SRC.sff22, SRC.conv_one_off_rounding, SRC.seml16b],
  )


def _kostforman() -> list[LawScenario]:
  value = round_ore_double(15 * Y2026.kostforman_lunch)
  return [
    _payslip(
      "LB-32",
      "Kostförmån: 15 free lunches at the 2026 schablon",
      PayslipInputs(employee=ANNA, period=OCT, lines=[benefit_line("benefit_meals", value)]),
      totals(ANNA, 40000, benefits=value, vacation_accrual=procent(40000)),
      "Förmånsvärde = 15 × 124 kr. It enters the tax base and the avgiftsunderlag but is not paid out and not in the semesterunderlag.",
      [SRC.kostforman2026, SRC.processing_order],
    ),
    _payslip(
      "LB-33",
      "Kostförmån fully paid by the employee through nettolöneavdrag: no taxable benefit",
      PayslipInputs(employee=ANNA, period=OCT, lines=[benefit_line("benefit_meals", value), net_deduction_line("net_deduction_benefit_payment", -value)]),
      totals(ANNA, 40000, benefits=0, net_deductions=value, vacation_accrual=procent(40000)),
      "The employee pays at least the schablonvärde: the taxable förmånsvärde is 0; the payment still leaves the net pay.",
      [SRC.kostforman2026, SRC.processing_order],
    ),
  ]


def _declared_avgifter() -> LawScenario:
  rows = [{"basis": 30000.99, "rate": 0.3142, "category": "standard"} for _ in range(4)]
  underlag = 4 * math.trunc(30000.99)
  return Scenario(
    id="LB-34",
    title="Declared avgifter: whole-krona underlag per employee, avgift per sats with öre dropped",
    area="law-baseline",
    status="runnable",
    kind="declared-avgifter",
    inputs=DeclaredAvgifterInputs(rows),
    expected=DeclaredAvgifterExpected(underlag, math.trunc((underlag * 3142) / 10000)),
    formula="Underlag per individuppgift in whole kronor (öre dropped), summed per sats; avgift = sum × 31,42 %, öre dropped.",
    sources=[SRC.sff22, SRC.agi_truncation],
  )


LAW_SCENARIOS: tuple[LawScenario, ...] = (
  *_full_and_partial_months(),
  *_sick_three_days_and_the_karens_anchor(),
  *_sickness_crossing_day_15(),
  *_aterinsjuknande_and_hogriskskydd(),
  *_vab_and_parental_leave(),
  _vacation_sammaloneregeln("LB-17", 0.0043),
  _vacation_sammaloneregeln("LB-18", 0.008),
  _vacation_procentregeln("LB-19", None),
  _vacation_procentregeln("LB-20", 0.13),
  *_fortnox_day_values(),
  _termination(),
  *_part_time_and_hourly(),
  *_avgifter_age_tiers(),
  _one_off_tax_rounding("LB-30", "truncate"),
  _one_off_tax_rounding("LB-31", "nearest"),
  *_kostforman(),
  _declared_avgifter(),
)
