"""Area b of the payroll scenario catalogue, the valuation of the semesterlöneskuld on 2920/2940 (port of Accounted's
src/lib/salary/__tests__/scenarios/vacation-liability.scenarios.ts).

Runnable: the day value (day_value_sek, the estimate the year close, the MCP vacation-balance tool and the v1 route
share), the year-close preview (preview_vacation_year_close), the per-run accrual, the valuation on a date
(compute_vacation_liability) with its vacation_day_value conventions, and the remeasurement verifikat that books the
difference to 2920/2940 (build_remeasure_plan; the 'remeasure' method books it at every run, "stäm av" on a date).
"""

from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field, replace
from typing import Any, Literal

from api.common.js_json import js_number
from api.money import round_ore_double, sum_ore, to_double
from api.tests.salary.scenarios.catalogue import SRC, Anchor, Scenario, SourceRef
from api.tests.salary.scenarios.formulas import Y2026, avgift_rate
from api.tests.salary.scenarios.harness import EmployeeSpec, PayPeriod, PayslipExpected, PayslipInputs

type MonthlyVacationRule = Literal["sammaloneregeln", "procentregeln"]


@dataclass(frozen=True, slots=True)
class DayValueInputs:
  """The employee master fields the day valuation reads (day_value_sek)."""

  employee: Mapping[str, Any]


@dataclass(frozen=True, slots=True)
class DayValueExpected:
  day_value: float


@dataclass(frozen=True, slots=True, kw_only=True)
class YearCloseEmployee:
  birth_year: int = 1985
  vacation_rule: MonthlyVacationRule = "sammaloneregeln"
  monthly_salary: float = 30000
  vacation_days_per_year: float = 25
  semestertillagg_rate: float = 0.0043
  vacation_pay_rate: float | None = None


@dataclass(frozen=True, slots=True, kw_only=True)
class ClosingLedger:
  taken_days: float
  entitled_days: float = 25
  saved_days: Mapping[str, float] = field(default_factory=dict)


@dataclass(frozen=True, slots=True, kw_only=True)
class YearCloseInputs:
  """One employee's closing-year ledger row and master data, as preview_vacation_year_close reads them.

  earning_year_semesterunderlag is what the earning year's payslips booked (procentregeln); the runner feeds it to the
  year close as twelve booked monthly payslips of equal base in the closing year (the calendar basis earns and takes in
  the same year), the shape procentregeln_liability reads."""

  closing_year_start: str = "2025-01-01"
  employee: YearCloseEmployee = YearCloseEmployee()
  ledger: ClosingLedger = ClosingLedger(taken_days=10)
  booked_2920: float = 10000
  booked_2940: float = 3142
  earning_year_semesterunderlag: float | None = None


@dataclass(frozen=True, slots=True, kw_only=True)
class YearCloseExpected:
  """None is a figure the scenario leaves out."""

  day_value_sek: float
  computed_liability: float
  remaining_days: float | None = None
  saveable_days: float | None = None
  untaken_below_floor_days: float | None = None
  saved_days_after: Mapping[str, float] | None = None
  avgifter_rate: float | None = None
  computed_avgifter: float | None = None
  drift_2920: float | None = None
  drift_2940: float | None = None


@dataclass(frozen=True, slots=True, kw_only=True)
class TrueUpEmployee:
  """remaining_days: paid days still owed at month end (entitled + saved - taken). The runner hands this count to the
  valuation as the employee's owed days: how the engine counts days on a date (earned share under the calendar basis,
  earning days under the statutory one) is the subject of VL-07, VL-10 and the valuation's own tests, not of the
  true-up."""

  label: str
  vacation_rule: MonthlyVacationRule
  monthly_salary: float
  semestertillagg_rate: float
  birth_year: int
  remaining_days: float


@dataclass(frozen=True, slots=True, kw_only=True)
class TrueUpInputs:
  """Monthly true-up: book the difference between the day-valued target and what 2920/2940 hold. as_of_date is the
  month's last day."""

  month: str
  as_of_date: str
  employees: Sequence[TrueUpEmployee]
  booked_2920: float
  booked_2940: float


@dataclass(frozen=True, slots=True, kw_only=True)
class TrueUpExpected:
  """A positive entry is debit 7290 / credit 2920 (and 7519 / 2940); a negative one the reverse."""

  day_values: Sequence[float]
  target_2920: float
  target_2940: float
  entry_2920: float
  entry_2940: float


@dataclass(frozen=True, slots=True, kw_only=True)
class K2Assumptions:
  """The assumptions of the published K2 example."""

  avgifter_rate: float
  avtalade_avgifter: float
  pension_share: float
  slp_rate: float


@dataclass(frozen=True, slots=True, kw_only=True)
class ConventionInputs:
  """A day-value convention valued on a date: one sammalöneregeln employee with `days` owed, under the company's
  vacation_day_value (salary_share 0,046 is percent_4_6)."""

  days: float
  tillagg: float
  as_of_date: str = "2026-10-31"
  monthly_salary: float = 30000
  salary_share: float = 0.046
  birth_year: int = 1985
  k2: K2Assumptions | None = None


@dataclass(frozen=True, slots=True, kw_only=True)
class ConventionExpected:
  """avgifter: lagstadgade avgifter at the employee's tier rate of the settlement year. avtalade and slp: K2 exempel
  17 b also provisions avtalade avgifter and SLP on the pension part."""

  per_day: float
  liability: float
  avgifter: float
  avtalade: float | None = None
  slp: float | None = None


type LiabilityScenario = (
  Scenario[DayValueInputs, DayValueExpected]
  | Scenario[YearCloseInputs, YearCloseExpected]
  | Scenario[PayslipInputs, PayslipExpected]
  | Scenario[TrueUpInputs, TrueUpExpected]
  | Scenario[ConventionInputs, ConventionExpected]
)


# Fixtures and expected-side valuation

MONTHLY: Mapping[str, Any] = {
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


def sammalone_day_value(monthly: float, tillagg: float) -> float:
  """Sammalöneregeln day value: dagslön (månadslön / 21) plus the tillägg, the sum rounded to öre."""
  return round_ore_double(monthly / 21 + monthly * tillagg)


def procent_day_value(monthly: float, rate: float, days: float = 25) -> float:
  """Procentregeln day value for a monthly salary: 12 × månadslön × rate / entitled days."""
  return round_ore_double((12 * monthly * rate) / days)


DAY_VALUE_SOURCES = (SRC.conv_day_value, SRC.k2_1710)
TRUE_UP_SOURCES = (SRC.k2_1710, SRC.vac_accrual, SRC.conv_day_value, SRC.seml16a1, SRC.remeasure_plan)


def true_up(inputs: TrueUpInputs) -> TrueUpExpected:
  day_values = [
    sammalone_day_value(e.monthly_salary, e.semestertillagg_rate)
    if e.vacation_rule == "sammaloneregeln"
    else procent_day_value(e.monthly_salary, Y2026.procentregeln)
    for e in inputs.employees
  ]
  liabilities = [round_ore_double(e.remaining_days * value) for e, value in zip(inputs.employees, day_values, strict=True)]
  target_2920 = to_double(sum_ore(liabilities))
  target_2940 = to_double(
    sum_ore(
      round_ore_double(liability * avgift_rate("exempt" if e.birth_year <= 1937 else "reduced" if e.birth_year <= 1958 else "standard"))
      for e, liability in zip(inputs.employees, liabilities, strict=True)
    )
  )
  return TrueUpExpected(
    day_values=day_values,
    target_2920=target_2920,
    target_2940=target_2940,
    entry_2920=round_ore_double(target_2920 - inputs.booked_2920),
    entry_2940=round_ore_double(target_2940 - inputs.booked_2940),
  )


def _day_value(
  id_: str, title: str, over: Mapping[str, Any], day_value: float, formula: str, sources: Sequence[SourceRef], anchors: Sequence[Anchor] = ()
) -> LiabilityScenario:
  return Scenario(
    id=id_,
    title=title,
    area="vacation-liability",
    status="runnable",
    kind="day-value",
    inputs=DayValueInputs({**MONTHLY, **over}),
    expected=DayValueExpected(day_value),
    formula=formula,
    sources=[*DAY_VALUE_SOURCES, *sources],
    anchors=anchors,
  )


def _day_values() -> list[LiabilityScenario]:
  return [
    _day_value(
      "VL-01",
      "Day value, sammalöneregeln 0,43 %: dagslön plus semestertillägg",
      {},
      sammalone_day_value(30000, 0.0043),
      "Day value = månadslön / 21 + månadslön × 0,43 % (the salary runs on per day off, plus the tillägg per betald dag).",
      [SRC.seml16a1, SRC.seml16a, SRC.fortnox_procent],
      [
        Anchor(
          "Fortnox: semestertillägg for 25 days at 30 000 kr, (30 000 × 0,43 %) × 25 = 3 225 kr",
          round_ore_double(25 * round_ore_double(30000 * 0.0043)),
          3225,
          0,
        )
      ],
    ),
    _day_value(
      "VL-02",
      "Day value, procentregeln 12 %, monthly salary 40 000 kr",
      {"vacation_rule": "procentregeln", "monthly_salary": 40000},
      procent_day_value(40000, Y2026.procentregeln),
      "Day value = 12 % × (12 × månadslön) / 25 entitled days.",
      [SRC.seml16b, SRC.vac_procent],
    ),
    _day_value(
      "VL-03",
      "Day value, procentregeln at a kollektivavtal rate of 13 %",
      {"vacation_rule": "procentregeln", "monthly_salary": 40000, "vacation_pay_rate": 0.13},
      procent_day_value(40000, 0.13),
      "Day value = 13 % × (12 × månadslön) / 25: an agreement rate above the statutory 12 % replaces it.",
      [SRC.seml16b],
    ),
    _day_value(
      "VL-04",
      "Day value, hourly employee under procentregeln (185 kr, 40 h a week)",
      {"vacation_rule": "procentregeln", "salary_type": "hourly", "monthly_salary": 0, "hourly_rate": 185},
      round_ore_double((185 * 40 * 52 * Y2026.procentregeln) / 25),
      "Day value = timlön × 40 h × 52 weeks × 12 % / 25.",
      [SRC.seml16b],
    ),
  ]


def _percent_4_6_conventions() -> list[LiabilityScenario]:
  """The 4,6 % day-value convention (vacation_day_value = percent_4_6)."""
  k2 = K2Assumptions(avgifter_rate=0.3, avtalade_avgifter=0.06, pension_share=0.05, slp_rate=0.24)
  inputs = ConventionInputs(days=100, tillagg=0.008, k2=k2)
  per_day = round_ore_double(inputs.monthly_salary * (inputs.salary_share + inputs.tillagg))
  liability = round_ore_double(per_day * inputs.days)
  avgifter_k2 = round_ore_double(liability * k2.avgifter_rate)
  avtalade = round_ore_double(liability * k2.avtalade_avgifter)
  slp = round_ore_double(liability * k2.pension_share * k2.slp_rate)
  avgifter = round_ore_double(liability * Y2026.avgifter_standard)
  k2_anchors = [
    Anchor("K2 17 b: semesterlöneskuld 162 000 kr", liability, 162000, 0),
    Anchor("K2 17 b: arbetsgivaravgifter 48 600 kr (at the example's 30 %)", avgifter_k2, 48600, 0),
    Anchor("K2 17 b: avtalade avgifter 9 720 kr", avtalade, 9720, 0),
    Anchor("K2 17 b: särskild löneskatt 1 944 kr", slp, 1944, 0),
    Anchor("K2 17 b: total 222 264 kr", round_ore_double(liability + avgifter_k2 + avtalade + slp), 222264, 0),
  ]
  spiris = ConventionInputs(days=10, tillagg=0.0043)
  spiris_day = round_ore_double(spiris.monthly_salary * (spiris.salary_share + spiris.tillagg))
  spiris_liability = round_ore_double(spiris_day * spiris.days)
  return [
    Scenario(
      id="VL-05",
      title="K2 example 17 b: a vacation day valued at 5,4 % of månadslön (4,6 % lön + 0,8 % tillägg)",
      area="vacation-liability",
      status="runnable",
      kind="convention",
      inputs=inputs,
      expected=ConventionExpected(per_day=per_day, liability=liability, avgifter=avgifter),
      formula="Day value = månadslön × (4,6 % + tillägg) (vacation_day_value = percent_4_6, tillägg 0,8 %). Liability = day value × days owed; "
      + "lagstadgade avgifter on it at the employee's 2026 tier rate (31,42 %), where the K2 example assumes 30 % (pinned in the anchors). "
      + "The example's avtalade avgifter and SLP are VL-17.",
      sources=[SRC.k2_17b, SRC.k2_1710, SRC.avgifter_total],
      anchors=k2_anchors,
    ),
    Scenario(
      id="VL-17",
      title="K2 example 17 b: avtalade avgifter (6 %) and SLP on the pension part provisioned with the semesterlöneskuld",
      area="vacation-liability",
      status="todo",
      todo_reason="the valuation provisions only lagstadgade avgifter (2940); no avtalade avgifter or SLP on the liability",
      kind="convention",
      inputs=inputs,
      expected=ConventionExpected(per_day=per_day, liability=liability, avgifter=avgifter, avtalade=avtalade, slp=slp),
      formula="Avtalade avgifter = liability × 6 %; SLP = liability × pension share 5 % × 24 % (the example's särskild löneskatt rate).",
      sources=[SRC.k2_17b],
      anchors=k2_anchors,
    ),
    Scenario(
      id="VL-06",
      title="Sammalöneregeln day value as månadslön × (4,6 % + 0,43 %) (Spiris convention)",
      area="vacation-liability",
      status="runnable",
      kind="convention",
      inputs=spiris,
      expected=ConventionExpected(per_day=spiris_day, liability=spiris_liability, avgifter=round_ore_double(spiris_liability * Y2026.avgifter_standard)),
      formula="Day value = månadslön × (4,6 % + 0,43 %) under vacation_day_value = percent_4_6; the default daily_divisor gives "
      + "månadslön / 21 + månadslön × 0,43 % (VL-01).",
      sources=[SRC.spiris_sammalon, SRC.k2_17b, SRC.conv_day_value4_6],
    ),
  ]


def _year_close(
  id_: str, title: str, inputs: YearCloseInputs, expected: YearCloseExpected, formula: str, sources: Sequence[SourceRef], note: str | None = None
) -> LiabilityScenario:
  return Scenario(
    id=id_,
    title=title,
    area="vacation-liability",
    status="runnable",
    kind="year-close",
    inputs=inputs,
    expected=expected,
    formula=formula,
    sources=sources,
    note=note,
  )


def _year_closes() -> list[LiabilityScenario]:
  base = YearCloseInputs()
  dv = sammalone_day_value(30000, 0.0043)
  liability = round_ore_double(15 * dv)
  avg = round_ore_double(liability * Y2026.avgifter_standard)
  raised = sammalone_day_value(42000, 0.0043)
  semesterunderlag = 12 * 40000
  law_day = round_ore_double((Y2026.procentregeln * semesterunderlag) / 25)
  saved_days = 3
  saved_remaining = 7
  return [
    _year_close(
      "VL-07",
      "Year close after ten days taken: fifteen days owed, drift against the booked 2920/2940",
      base,
      YearCloseExpected(
        day_value_sek=dv,
        remaining_days=15,
        saveable_days=5,
        untaken_below_floor_days=10,
        avgifter_rate=Y2026.avgifter_standard,
        computed_liability=liability,
        computed_avgifter=avg,
        drift_2920=round_ore_double(liability - base.booked_2920),
        drift_2940=round_ore_double(avg - base.booked_2940),
      ),
      "Liability = (entitled \u2212 taken) × day value; avgifter on it at the settlement year's rate (31,42 %). Only days above 20 are saveable; "
      + "the rest is flagged. Drift = target \u2212 booked, posted as one adjustment.",
      [SRC.k2_1710, SRC.seml18, SRC.vac_accrual, SRC.conv_day_value],
    ),
    _year_close(
      "VL-08",
      "Sammalöneregeln after a raise to 42 000 kr: every owed day is revalued at the new salary",
      replace(base, employee=YearCloseEmployee(monthly_salary=42000)),
      YearCloseExpected(day_value_sek=raised, computed_liability=round_ore_double(15 * raised)),
      "Semesterlön under sammalöneregeln is the månadslön current at the semestertillfälle, so the owed days are valued at 42 000 kr.",
      [SRC.seml16a1, SRC.seml16a, SRC.k2_1710],
    ),
    _year_close(
      "VL-09",
      "Procentregeln after a raise from 40 000 to 42 000 kr: owed days keep the earning year's value",
      replace(base, employee=YearCloseEmployee(vacation_rule="procentregeln", monthly_salary=42000), earning_year_semesterunderlag=semesterunderlag),
      YearCloseExpected(day_value_sek=law_day, computed_liability=round_ore_double(15 * law_day)),
      "Earning year 2025 paid 12 × 40 000 kr. Semesterlön = 12 % of that förfallen lön / 25 days, whatever the salary is when the days are taken. "
      + "The raise to 42 000 kr changes next year's accrual, not the value of days already earned.",
      [SRC.seml16b, SRC.seml7, SRC.k2_1710],
      note="Was an engine bug: the year close valued a procentregeln day from the CURRENT monthly_salary (15 × 2 419,20 instead of "
      + "15 × 2 304,00, 1 728 kr too much). Fixed: procentregeln-liability.ts prices owed days "
      + "from the earning year's booked semesterunderlag, as the payout does.",
    ),
    _year_close(
      "VL-10",
      "Saved days: 7 untaken (5 saveable, 2 flagged) plus 3 saved from 2023, all valued at the current day value",
      replace(base, ledger=ClosingLedger(taken_days=18, saved_days={"2023": saved_days})),
      YearCloseExpected(
        day_value_sek=dv,
        remaining_days=saved_remaining,
        saveable_days=5,
        untaken_below_floor_days=2,
        saved_days_after={"2023": saved_days, "2025": 5},
        computed_liability=round_ore_double((saved_remaining + saved_days) * dv),
      ),
      "Days above 20 may be saved (max 25 \u2212 20 = 5); saved days count as earned in the most recent intjänandeår, so they carry the same day value. "
      + "Liability = (7 untaken + 3 saved) × day value.",
      [SRC.seml18, SRC.seml22, SRC.vac_saved, SRC.conv_day_value],
    ),
    _year_close(
      "VL-11",
      "Avgifter on the liability for an employee born 1958: 10,21 % in the settlement year 2026",
      replace(base, employee=YearCloseEmployee(birth_year=1958)),
      YearCloseExpected(
        day_value_sek=dv,
        avgifter_rate=Y2026.avgifter_reduced,
        computed_liability=liability,
        computed_avgifter=round_ore_double(liability * Y2026.avgifter_reduced),
      ),
      "The days are paid in 2026, when the employee is 67 at årets ingång: the provision uses 10,21 %, the rate of the payment year.",
      [SRC.k2_1710, SRC.avgifter_reduced, SRC.vac_accrual],
    ),
  ]


def _per_run_accrual() -> LiabilityScenario:
  accrual = round_ore_double(40000 * Y2026.sammalone_tillagg * (25 / 12))
  return Scenario(
    id="VL-12",
    title="Monthly accrual under sammalöneregeln: the earned share of the semestertillägg only",
    area="vacation-liability",
    status="runnable",
    kind="payslip",
    inputs=PayslipInputs(
      employee=EmployeeSpec(
        salary_type="monthly",
        monthly_salary=40000,
        personnummer="198504120000",
        tax_table=33,
        vacation_rule="sammaloneregeln",
        employment_start="2019-03-01",
      ),
      period=PayPeriod("2026-10-01", "2026-10-31", "2026-10-23"),
    ),
    expected=PayslipExpected(vacation_accrual=accrual, vacation_accrual_avgifter=round_ore_double(accrual * Y2026.avgifter_standard)),
    formula="Accrual = månadslön × 0,43 % × 25 / 12 per month. The dagslön part of the day value (VL-01) is not accrued per run: "
    + "under the accrual method it reaches 2920 only through the year-close drift; the remeasure method (VL-13 to VL-16) moves it every month.",
    sources=[SRC.conv_sammalone_accrual, SRC.vac_accrual, SRC.seml16a],
  )


def _true_up_scenario(id_: str, title: str, inputs: TrueUpInputs, formula: str, sources: Sequence[SourceRef] = TRUE_UP_SOURCES) -> LiabilityScenario:
  return Scenario(
    id=id_,
    title=title,
    area="vacation-liability",
    status="runnable",
    kind="true-up",
    inputs=inputs,
    expected=true_up(inputs),
    formula=formula,
    sources=sources,
  )


def _true_ups() -> list[LiabilityScenario]:
  """The monthly true-up (remeasure method, stäm av)."""
  anna = TrueUpEmployee(label="Anna", vacation_rule="sammaloneregeln", monthly_salary=30000, semestertillagg_rate=0.0043, birth_year=1985, remaining_days=15)
  first = TrueUpInputs(month="2026-10", as_of_date="2026-10-31", employees=[anna], booked_2920=20000, booked_2940=6284)
  first_expected = true_up(first)
  november = TrueUpInputs(
    month="2026-11", as_of_date="2026-11-30", employees=[anna], booked_2920=first_expected.target_2920, booked_2940=first_expected.target_2940
  )
  per_run_accruals = round_ore_double(9 * round_ore_double(30000 * Y2026.sammalone_tillagg * (25 / 12)))
  switch_on = TrueUpInputs(
    month="2026-10",
    as_of_date="2026-10-31",
    employees=[replace(anna, remaining_days=20)],
    booked_2920=per_run_accruals,
    booked_2940=round_ore_double(per_run_accruals * Y2026.avgifter_standard),
  )
  return [
    _true_up_scenario(
      "VL-13",
      "Monthly true-up: 2920/2940 brought to the day-valued target at month end",
      first,
      "Target 2920 = Σ remaining paid days × day value per employee; target 2940 = Σ each liability × the employee's avgift rate. "
      + "Entry = target \u2212 booked: debit 7290 / credit 2920 and debit 7519 / credit 2940 when positive, "
      + "the reverse when negative. One verifikat per month.",
    ),
    _true_up_scenario(
      "VL-14",
      "True-up the month after a raise to 33 000 kr: all fifteen owed days revalued",
      replace(november, employees=[replace(anna, monthly_salary=33000)]),
      "Booked = last month's target. New target at 33 000 kr; the entry is the revaluation only (sammalöneregeln follows the current salary).",
      [*TRUE_UP_SOURCES, SRC.seml16a1],
    ),
    _true_up_scenario(
      "VL-15",
      "True-up after five vacation days taken: the liability falls by five day values",
      replace(november, employees=[replace(anna, remaining_days=10)]),
      "Remaining 10 days. The entry is negative: debit 2920 / credit 7290 and debit 2940 / credit 7519.",
    ),
    _true_up_scenario(
      "VL-16",
      "Switching the true-up on in October: one catch-up entry for everything the per-run accruals never booked",
      switch_on,
      f"2920 holds only nine months of tillägg accruals (9 × månadslön × 0,43 % × 25 / 12 = {js_number(per_run_accruals)}). "
      + "The first true-up books target \u2212 booked in one verifikat dated in the first open period, never in a locked one (PROCESS.md P8).",
      [*TRUE_UP_SOURCES, SRC.conv_sammalone_accrual],
    ),
  ]


LIABILITY_SCENARIOS: tuple[LiabilityScenario, ...] = (
  *_day_values(),
  *_percent_4_6_conventions(),
  *_year_closes(),
  _per_run_accrual(),
  *_true_ups(),
)
