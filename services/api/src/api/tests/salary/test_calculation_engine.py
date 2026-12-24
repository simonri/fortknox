"""Port of src/lib/salary/__tests__/calculation-engine.test.ts (154 cases): the per-employee salary calculation.

The TS mocked ../personnummer; here the same mock replaces decrypt_personnummer and calculate_age_at_year_start at the
engine's import site. The whole input space is also pinned by the parity fixture calculate_salary (2 500 seeded
cases); these are the named scenarios. roundOre in an expectation is round_ore_double (the engine computes on the
TS's doubles)."""

from collections.abc import Callable
from typing import Any

import pytest
from api.money import js_math_round, round_ore_double
from api.salary.calculation_engine import calculate_avgifter_rate, calculate_salary, prorate_base_salary_for_period
from api.salary.calculation_policy import DEFAULT_SALARY_CALCULATION_POLICY, parse_policy
from api.salary.derive_absence_line_items import derive_absence_line_items
from api.salary.line_item_roles import payslip_line_flags
from api.salary.work_schedule import daily_divisor
from api.tests.salary.engine_support import CONFIG_2026, close_to, find_step, matches, mock_personnummer

CONFIG = CONFIG_2026
EMPTY: list[dict[str, Any]] = []


@pytest.fixture(autouse=True)
def _personnummer(monkeypatch: pytest.MonkeyPatch) -> None:
  mock_personnummer(monkeypatch)


def r2(x: float) -> float:
  return js_math_round(x * 100) / 100


def basic(**overrides: Any) -> dict[str, Any]:
  return {
    "employmentType": "employee",
    "salaryType": "monthly",
    "monthlySalary": 40000,
    "employmentDegree": 100,
    "taxTableNumber": None,
    "taxColumn": 1,
    "isSidoinkomst": False,
    "jamkningPercentage": None,
    "jamkningValidFrom": None,
    "jamkningValidTo": None,
    "fSkattStatus": "a_skatt",
    "personnummer": "mock_standard",
    "paymentDate": "2026-04-25",
    "vacationRule": "procentregeln",
    "vacationDaysPerYear": 25,
    "semestertillaggRate": 0.0043,
    "vaxaStodEligible": False,
    "vaxaStodStart": None,
    "vaxaStodEnd": None,
    "lineItems": [],
    **overrides,
  }


def item(
  item_type: str,
  amount: float,
  *,
  taxable: bool = True,
  avgift: bool = True,
  vacation: bool = False,
  gross_deduction: bool = False,
  net_deduction: bool = False,
  **extra: Any,
) -> dict[str, Any]:
  return {
    "itemType": item_type,
    "amount": amount,
    "isTaxable": taxable,
    "isAvgiftBasis": avgift,
    "isVacationBasis": vacation,
    "isGrossDeduction": gross_deduction,
    "isNetDeduction": net_deduction,
    **extra,
  }


def base_line(amount: float, item_type: str = "monthly_salary") -> dict[str, Any]:
  """The base salary line item the API auto-creates before the engine runs."""
  return item(item_type, amount, vacation=True)


def calc(input_: dict[str, Any], rates: list[dict[str, Any]] | None = None, config: dict[str, Any] | None = None) -> dict[str, Any]:
  return calculate_salary(input_, config or CONFIG, EMPTY if rates is None else rates)


def step(result: dict[str, Any], predicate: Callable[[dict[str, Any]], bool]) -> dict[str, Any] | None:
  return find_step(result["steps"], predicate)


class TestCalculateSalary:
  def test_deducts_a_derived_absence_row_once_even_though_it_carries_is_gross_deduction(self) -> None:
    # 31 500 kr monthly, one VAB day at daily rate 1 500: gross must be 30 000, not 28 500.
    result = calc(basic(monthlySalary=31500, lineItems=[item("vab", -1500, vacation=True, gross_deduction=True)]))
    assert result["grossSalary"] == 30000
    assert result["grossDeductions"] == 0

  def test_still_applies_a_genuine_bruttoloneavdrag_next_to_absence_rows(self) -> None:
    result = calc(basic(monthlySalary=31500, lineItems=[item("sick_karens", -1163.08, gross_deduction=True), item("deduction", -1000, gross_deduction=True)]))
    assert result["grossSalary"] == 29336.92
    assert result["grossDeductions"] == 1000

  def test_calculates_basic_monthly_salary_correctly(self) -> None:
    result = calc(basic())
    assert result["grossSalary"] == 40000
    # With no tax table, falls back to 30 %.
    assert result["taxWithheld"] == 12000
    assert result["netSalary"] == 28000
    assert result["avgifterRate"] == 0.3142
    assert result["avgifterAmount"] == r2(40000 * 0.3142)
    assert result["vacationAccrual"] == r2(40000 * 0.12)
    assert len(result["steps"]) > 0

  def test_applies_employment_degree(self) -> None:
    result = calc(basic(employmentDegree=50))
    assert result["grossSalary"] == 20000
    assert result["taxWithheld"] == 6000
    assert result["netSalary"] == 14000

  def test_calculates_hourly_salary(self) -> None:
    result = calc(basic(salaryType="hourly", monthlySalary=0, hourlyRate=250, hoursWorked=160))
    assert result["grossSalary"] == 40000

  def test_applies_sidoinkomst_flat_30_percent(self) -> None:
    assert calc(basic(isSidoinkomst=True))["taxWithheld"] == 12000

  def test_exempts_f_skatt_compensation_from_withholding_and_employer_contributions(self) -> None:
    result = calc(basic(fSkattStatus="f_skatt"))
    assert result["taxWithheld"] == 0
    assert result["netSalary"] == 40000
    assert result["avgifterRate"] == 0
    assert result["avgifterAmount"] == 0
    assert result["avgifterBasis"] == 0
    assert result["avgifterCategory"] == "exempt"
    assert result["vacationAccrualAvgifter"] == 0
    assert result["totalEmployerCost"] == result["grossSalary"] + result["vacationAccrual"]

  def test_applies_unverified_flat_30_percent(self) -> None:
    assert calc(basic(fSkattStatus="not_verified"))["taxWithheld"] == 12000

  def test_applies_jamkning_when_valid(self) -> None:
    result = calc(basic(jamkningPercentage=15, jamkningValidFrom="2026-01-01", jamkningValidTo="2026-12-31"))
    assert result["taxWithheld"] == 6000

  def test_does_not_apply_jamkning_when_valid_to_is_null(self) -> None:
    # #2058: an incomplete beslut is inert; rows stored before the write paths refused it fall back to the table.
    result = calc(basic(jamkningPercentage=15, jamkningValidFrom="2026-01-01", jamkningValidTo=None, paymentDate="2026-04-25"))
    assert result["taxWithheld"] == 12000

  def test_does_not_apply_jamkning_when_valid_from_is_null(self) -> None:
    result = calc(basic(jamkningPercentage=15, jamkningValidFrom=None, jamkningValidTo="2026-12-31", paymentDate="2026-04-25"))
    assert result["taxWithheld"] == 12000

  def test_does_not_apply_jamkning_when_outside_date_range(self) -> None:
    result = calc(basic(jamkningPercentage=15, jamkningValidFrom="2025-01-01", jamkningValidTo="2025-12-31", paymentDate="2026-04-25"))
    assert result["taxWithheld"] == 12000

  def test_handles_line_item_additions(self) -> None:
    result = calc(basic(lineItems=[item("bonus", 5000, vacation=True)]))
    assert result["grossSalary"] == 45000
    assert result["taxWithheld"] == 13500

  def test_applies_gross_deductions_before_tax(self) -> None:
    result = calc(basic(lineItems=[item("gross_deduction_pension", -5000, gross_deduction=True)]))
    assert result["grossSalary"] == 35000
    assert result["grossDeductions"] == 5000
    assert result["taxWithheld"] == 10500

  def test_applies_net_deductions_after_tax(self) -> None:
    result = calc(basic(lineItems=[item("net_deduction_advance", -3000, taxable=False, avgift=False, net_deduction=True)]))
    assert result["grossSalary"] == 40000
    assert result["taxWithheld"] == 12000
    assert result["netDeductions"] == 3000
    assert result["netSalary"] == 25000

  def test_calculates_vacation_accrual_with_procentregeln(self) -> None:
    result = calc(basic(vacationRule="procentregeln", vacationDaysPerYear=25))
    assert result["vacationAccrual"] == r2(40000 * 0.12)

  def test_uses_14_4_percent_for_30_plus_vacation_days(self) -> None:
    result = calc(basic(vacationRule="procentregeln", vacationDaysPerYear=30))
    assert result["vacationAccrual"] == r2(40000 * 0.144)

  def test_pays_semesterersattning_directly_when_vacation_rule_is_semesterersattning(self) -> None:
    result = calc(basic(vacationRule="semesterersattning", vacationDaysPerYear=25))
    expected = r2(40000 * 0.12)
    assert result["vacationCompensation"] == expected
    assert result["grossSalary"] == 40000 + expected
    assert result["vacationAccrual"] == 0
    assert result["vacationAccrualAvgifter"] == 0
    assert result["avgifterBasis"] == 40000 + expected

  def test_uses_14_4_percent_for_semesterersattning_with_30_plus_vacation_days(self) -> None:
    result = calc(basic(vacationRule="semesterersattning", vacationDaysPerYear=30))
    assert result["vacationCompensation"] == r2(40000 * 0.144)
    assert result["vacationAccrual"] == 0

  def test_semesterersattning_includes_vacation_basis_line_items(self) -> None:
    result = calc(basic(vacationRule="semesterersattning", vacationDaysPerYear=25, lineItems=[item("overtime", 5000, vacation=True)]))
    # 12 % x (40 000 base + 5 000 overtime) = 5 400.
    assert result["vacationCompensation"] == 5400
    assert result["grossSalary"] == 50400

  def test_does_not_double_count_base_salary_line_items_in_vacation_basis(self) -> None:
    # The API auto-creates a monthly_salary line item with amount = baseSalary and is_vacation_basis: the engine must
    # not add it on top of its own baseSalary.
    monthly = calc(basic(monthlySalary=40000, employmentDegree=50, vacationRule="procentregeln", lineItems=[base_line(20000)]))
    assert monthly["vacationAccrual"] == 2400

    comp = calc(basic(monthlySalary=40000, employmentDegree=50, vacationRule="semesterersattning", lineItems=[base_line(20000)]))
    assert comp["vacationCompensation"] == 2400
    assert comp["grossSalary"] == 22400

  def test_skips_accrual_when_vacation_rule_is_none(self) -> None:
    result = calc(basic(vacationRule="none"))
    assert result["vacationAccrual"] == 0
    assert result["vacationCompensation"] == 0
    assert result["grossSalary"] == 40000

  def test_adds_benefit_values_to_tax_base_but_not_gross(self) -> None:
    result = calc(basic(lineItems=[item("benefit_car", 3000)]))
    assert result["grossSalary"] == 40000
    assert result["benefitValues"] == 3000
    assert result["taxableIncome"] == 43000
    assert result["taxWithheld"] == 12900
    assert result["netSalary"] == 27100

  def test_includes_employer_cost_calculation(self) -> None:
    result = calc(basic())
    avgifter = r2(40000 * 0.3142)
    vacation = r2(40000 * 0.12)
    vacation_avgifter = r2(vacation * 0.3142)
    assert result["totalEmployerCost"] == r2(40000 + avgifter + vacation + vacation_avgifter)


# May 2026 has 21 workdays; an employee hired May 15 (Fri) works 11 of them: 40 000 x 11 / 21 = 20 952,38.
MAY = {"periodStart": "2026-05-01", "periodEnd": "2026-05-31"}


class TestPartialMonthEmploymentProration:
  def test_prorates_base_salary_for_an_employee_hired_mid_month(self) -> None:
    result = calc(basic(**MAY, employmentStart="2026-05-15", employmentEnd=None))
    assert close_to(result["grossSalary"], 20952.38)

  def test_prorates_base_salary_for_an_employee_terminated_mid_month(self) -> None:
    result = calc(basic(**MAY, employmentStart="2020-01-01", employmentEnd="2026-05-15"))
    assert close_to(result["grossSalary"], 20952.38)

  def test_does_not_prorate_when_the_employee_covers_the_full_period(self) -> None:
    assert calc(basic(**MAY, employmentStart="2024-01-01", employmentEnd=None))["grossSalary"] == 40000

  def test_returns_0_gross_when_employment_does_not_overlap_the_period(self) -> None:
    assert calc(basic(**MAY, employmentStart="2026-06-01", employmentEnd=None))["grossSalary"] == 0

  def test_combines_employment_proration_with_employment_degree(self) -> None:
    result = calc(basic(**MAY, employmentDegree=50, employmentStart="2026-05-15", employmentEnd=None))
    assert close_to(result["grossSalary"], 10476.19)

  def test_skips_proration_when_period_bounds_are_missing(self) -> None:
    assert calc(basic(employmentStart="2026-05-15", employmentEnd=None))["grossSalary"] == 40000

  def test_subtracts_unpaid_leave_once_on_top_of_proration(self) -> None:
    # 40 000 x 11/21 - 2 x 40 000/21 = 20 952,38 - 3 809,52 = 17 142,86.
    result = calc(basic(**MAY, employmentStart="2026-05-15", employmentEnd=None, lineItems=[item("unpaid_leave", -3809.52)]))
    assert close_to(result["grossSalary"], 17142.86)


class TestProrateBaseSalaryForPeriod:
  def test_returns_1_when_all_dates_are_missing(self) -> None:
    assert prorate_base_salary_for_period(None, None, None, None) == 1

  def test_returns_1_when_employment_fully_covers_the_period(self) -> None:
    assert prorate_base_salary_for_period("2020-01-01", None, "2026-05-01", "2026-05-31") == 1

  def test_returns_11_21_for_may_2026_mid_month_hire_on_the_15th(self) -> None:
    assert close_to(prorate_base_salary_for_period("2026-05-15", None, "2026-05-01", "2026-05-31"), 11 / 21, 6)

  def test_returns_0_when_employment_ends_before_the_period_starts(self) -> None:
    assert prorate_base_salary_for_period("2020-01-01", "2026-04-30", "2026-05-01", "2026-05-31") == 0

  def test_returns_0_when_employment_starts_after_the_period_ends(self) -> None:
    assert prorate_base_salary_for_period("2026-06-01", None, "2026-05-01", "2026-05-31") == 0


BASE: dict[str, Any] = {
  "monthlySalary": 40000,
  "employmentDegree": 100,
  "vacationDaysPerYear": 25,
  "semestertillaggRate": 0.0043,
  "lineItems": [base_line(40000)],
}


class TestKollektivavtalSemesterlonRate:
  """vacationPayRate, #2477."""

  def test_procentregeln_accrues_at_13_5_percent_instead_of_12(self) -> None:
    r = calc(basic(**BASE, vacationRule="procentregeln", vacationPayRate=0.135))
    assert r["vacationAccrual"] == round_ore_double(40000 * 0.135)
    assert r["vacationCompensation"] == 0
    s = step(r, lambda s: s["label"].startswith("Semesteravsättning (procentregeln"))
    assert s is not None
    assert s["label"] == "Semesteravsättning (procentregeln 13,5 %)"
    assert s["input"]["rate"] == 0.135

  def test_the_statutory_rate_for_the_entitlement_is_a_floor(self) -> None:
    below = calc(basic(**{**BASE, "vacationDaysPerYear": 30}, vacationRule="procentregeln", vacationPayRate=0.135))
    assert below["vacationAccrual"] == round_ore_double(40000 * 0.144)
    above = calc(basic(**{**BASE, "vacationDaysPerYear": 30}, vacationRule="procentregeln", vacationPayRate=0.15))
    assert above["vacationAccrual"] == round_ore_double(40000 * 0.15)

  def test_semesterersattning_pays_out_13_5_percent_into_gross(self) -> None:
    r = calc(basic(**BASE, vacationRule="semesterersattning", vacationPayRate=0.135))
    expected = round_ore_double(40000 * 0.135)
    assert r["vacationCompensation"] == expected
    assert r["grossSalary"] == 40000 + expected
    assert r["vacationAccrual"] == 0

  def test_null_and_undefined_mean_the_statutory_rate(self) -> None:
    before = calc(basic(**BASE, vacationRule="procentregeln"))
    with_null = calc(basic(**BASE, vacationRule="procentregeln", vacationPayRate=None))
    assert with_null["vacationAccrual"] == before["vacationAccrual"]
    assert with_null["vacationAccrual"] == round_ore_double(40000 * 0.12)
    assert with_null["netSalary"] == before["netSalary"]

  def test_sammaloneregeln_ignores_vacation_pay_rate(self) -> None:
    without = calc(basic(**BASE, vacationRule="sammaloneregeln"))
    with_rate = calc(basic(**BASE, vacationRule="sammaloneregeln", vacationPayRate=0.135))
    assert with_rate["vacationAccrual"] == without["vacationAccrual"]
    assert with_rate["vacationCompensation"] == 0


class TestHardeningVacationRuleContract:
  def test_procentregeln_12_percent_accrued_0_paid_out(self) -> None:
    r = calc(basic(**BASE, vacationRule="procentregeln"))
    assert (r["grossSalary"], r["vacationCompensation"], r["vacationAccrual"]) == (40000, 0, 4800)

  def test_semesterersattning_0_accrued_12_percent_paid_out_into_gross(self) -> None:
    r = calc(basic(**BASE, vacationRule="semesterersattning"))
    assert (r["grossSalary"], r["vacationCompensation"], r["vacationAccrual"]) == (44800, 4800, 0)

  def test_sammaloneregeln_only_tillagg_accrued_0_paid_out(self) -> None:
    r = calc(basic(**BASE, vacationRule="sammaloneregeln"))
    assert r["grossSalary"] == 40000
    assert r["vacationCompensation"] == 0
    # 40 000 x 0,43 % x 25/12 = 358,33.
    assert close_to(r["vacationAccrual"], 358.33, 1)

  def test_none_nothing_accrued_nothing_paid_out(self) -> None:
    r = calc(basic(**BASE, vacationRule="none"))
    assert (r["grossSalary"], r["vacationCompensation"], r["vacationAccrual"], r["vacationAccrualAvgifter"]) == (40000, 0, 0, 0)

  def test_procentregeln_and_semesterersattning_produce_identical_total_employer_cost(self) -> None:
    proc = calc(basic(**BASE, vacationRule="procentregeln"))
    semer = calc(basic(**BASE, vacationRule="semesterersattning"))
    assert close_to(semer["totalEmployerCost"], proc["totalEmployerCost"], 1)


class TestHardeningBoundaries:
  def test_vacation_days_per_year_29_uses_12_percent(self) -> None:
    assert close_to(calc(basic(vacationRule="procentregeln", vacationDaysPerYear=29))["vacationAccrual"], 40000 * 0.12, 1)

  def test_vacation_days_per_year_30_uses_14_4_percent(self) -> None:
    assert close_to(calc(basic(vacationRule="procentregeln", vacationDaysPerYear=30))["vacationAccrual"], 40000 * 0.144, 1)

  def test_semesterersattning_at_29_vs_30_days_flips_rate(self) -> None:
    r29 = calc(basic(vacationRule="semesterersattning", vacationDaysPerYear=29))
    r30 = calc(basic(vacationRule="semesterersattning", vacationDaysPerYear=30))
    assert close_to(r29["vacationCompensation"], 40000 * 0.12, 1)
    assert close_to(r30["vacationCompensation"], 40000 * 0.144, 1)

  def test_jamkning_expires_on_valid_to_inclusive(self) -> None:
    r = calc(basic(jamkningPercentage=10, jamkningValidFrom="2026-01-01", jamkningValidTo="2026-04-30", paymentDate="2026-04-30"))
    assert r["taxWithheld"] == 4000

  def test_jamkning_not_applied_the_day_after_valid_to(self) -> None:
    r = calc(basic(jamkningPercentage=10, jamkningValidFrom="2026-01-01", jamkningValidTo="2026-04-30", paymentDate="2026-05-01"))
    assert r["taxWithheld"] == 12000


class TestHardeningSammaloneregeln:
  def test_part_time_worker_gets_half_the_tillagg_of_a_full_timer(self) -> None:
    full = calc(basic(vacationRule="sammaloneregeln", monthlySalary=40000, employmentDegree=100, lineItems=[base_line(40000)]))
    half = calc(basic(vacationRule="sammaloneregeln", monthlySalary=40000, employmentDegree=50, lineItems=[base_line(20000)]))
    assert close_to(half["vacationAccrual"], full["vacationAccrual"] / 2, 1)

  def test_respects_custom_semestertillagg_rate(self) -> None:
    r = calc(basic(vacationRule="sammaloneregeln", semestertillaggRate=0.008, lineItems=[base_line(40000)]))
    # 40 000 x 0,8 % x 25/12 = 666,67.
    assert close_to(r["vacationAccrual"], 666.67, 1)

  def test_values_the_tillagg_on_the_monthly_salary_not_the_dagslon(self) -> None:
    r = calc(basic(vacationRule="sammaloneregeln", monthlySalary=36000, lineItems=[base_line(36000)]))
    # Semesterlagen 16a §: a share of the MONTHLY salary per vacation day, 25/12 days a month.
    assert close_to(r["vacationAccrual"], 322.5, 1)

  def test_accrues_a_day_at_exactly_the_tillagg_a_taken_day_is_valued_at(self) -> None:
    run = calc(basic(vacationRule="sammaloneregeln", monthlySalary=36000, semestertillaggRate=0.0043, lineItems=[base_line(36000)]))
    accrual_per_day = run["vacationAccrual"] / (25 / 12)
    # 2920 is credited here and relieved at monthly x tillägg per taken day: both must value a day identically.
    assert close_to(accrual_per_day, round_ore_double(36000 * 0.0043), 2)

  def test_does_not_take_the_schedule_divisor(self) -> None:
    r = calc(basic(vacationRule="sammaloneregeln", monthlySalary=30000, dailyDivisor=daily_divisor(4), lineItems=[base_line(30000)]))
    # A share of the MONTHLY salary per vacation day: 30 000 x 0,43 % x 25/12 whatever the workdays per week.
    assert close_to(r["vacationAccrual"], 268.75, 2)


VARIABLE_STEP = "Semesteravsättning rörliga lönedelar"


def _samma(*lines: dict[str, Any], **overrides: Any) -> dict[str, Any]:
  return calc(basic(**{"vacationRule": "sammaloneregeln", "monthlySalary": 30000, "lineItems": [base_line(30000), *lines], **overrides}))


class TestSammaloneregelnVariablePay:
  """Rörliga lönedelar (Semesterlagen 16 a § tredje stycket, #60 B)."""

  ob = item("ob_weekend", 5000, vacation=True)

  def test_accrues_12_percent_of_the_variable_pay_on_top_of_the_tillagg(self) -> None:
    with_ob = _samma(self.ob)
    assert _samma()["vacationAccrual"] == 268.75
    assert with_ob["vacationAccrual"] == 868.75
    assert with_ob["vacationAccrualAvgifter"] == round_ore_double(868.75 * 0.3142)
    assert with_ob["grossSalary"] == 35000
    assert matches(step(with_ob, lambda s: s["label"].startswith(VARIABLE_STEP)), {"input": {"variable_pay": 5000, "rate": 0.12}, "output": 600})

  def test_counts_every_semesterlonegrundande_wage_addition(self) -> None:
    lines = [("overtime_50", 1000), ("bonus", 2000), ("commission", 3000), ("other", 4000)]
    r = _samma(*(item(t, a, vacation=True) for t, a in lines))
    assert r["vacationAccrual"] == round_ore_double(268.75 + 10000 * 0.12)

  def test_leaves_out_absence_semesterersattning_and_lines_outside_the_semester_base(self) -> None:
    r = _samma(
      item("sick_day2_14", -800, vacation=True, gross_deduction=True),
      item("semesterersattning", 900, vacation=True),
      item("traktamente_taxable", 700),
      item("bonus", 600),
    )
    assert r["vacationAccrual"] == 268.75
    assert step(r, lambda s: s["label"].startswith(VARIABLE_STEP)) is None

  def test_uses_the_semesterlon_percentage(self) -> None:
    # 30 days: tillägg 30 000 x 0,43 % x 30/12 = 322,50, plus 5 000 x 14,4 %.
    assert _samma(self.ob, vacationDaysPerYear=30)["vacationAccrual"] == round_ore_double(322.5 + 5000 * 0.144)
    assert _samma(self.ob, vacationPayRate=0.135)["vacationAccrual"] == round_ore_double(268.75 + 5000 * 0.135)

  def test_a_negative_correction_of_variable_pay_lowers_the_accrual(self) -> None:
    assert _samma(self.ob, item("correction", -1000, vacation=True))["vacationAccrual"] == round_ore_double(268.75 + 4000 * 0.12)

  def test_a_run_without_variable_pay_is_unchanged(self) -> None:
    labels = [s["label"] for s in _samma()["steps"]]
    assert [label for label in labels if label.startswith("Semesteravsättning")] == ["Semesteravsättning (sammalöneregeln, tillägg 0,43 %)"]

  def test_procentregeln_keeps_the_variable_pay_in_its_own_12_percent_base_counted_once(self) -> None:
    r = _samma(self.ob, vacationRule="procentregeln")
    assert r["vacationAccrual"] == round_ore_double(35000 * 0.12)
    assert step(r, lambda s: s["label"].startswith(VARIABLE_STEP)) is None


class TestHardeningRealisticCombinedScenarios:
  def test_monthly_worker_with_overtime_benefit_pension_deduction_semesterersattning(self) -> None:
    r = calc(
      basic(
        vacationRule="semesterersattning",
        vacationDaysPerYear=25,
        lineItems=[
          base_line(40000),
          item("overtime", 5000, vacation=True),
          item("benefit_car", 3000),
          item("gross_deduction_pension", -2000, gross_deduction=True),
        ],
      )
    )
    assert r["vacationCompensation"] == 5400
    assert r["grossSalary"] == 48400
    assert r["taxableIncome"] == 51400
    assert r["taxWithheld"] == 15420
    assert r["avgifterBasis"] == 51400
    assert r["vacationAccrual"] == 0

  def test_hourly_worker_with_no_manual_line_items_still_gets_correct_semesterersattning(self) -> None:
    r = calc(
      basic(
        salaryType="hourly", monthlySalary=0, hourlyRate=250, hoursWorked=160, vacationRule="semesterersattning", lineItems=[base_line(40000, "hourly_salary")]
      )
    )
    assert r["vacationCompensation"] == 4800
    assert r["grossSalary"] == 44800

  def test_benefits_do_not_inflate_semesterersattning_basis(self) -> None:
    r = calc(basic(vacationRule="semesterersattning", lineItems=[base_line(40000), item("benefit_car", 10000)]))
    assert r["vacationCompensation"] == 4800


RULES = ("procentregeln", "sammaloneregeln", "none", "semesterersattning")


class TestHardeningInvariants:
  def test_net_salary_plus_tax_withheld_plus_net_deductions_is_gross_salary(self) -> None:
    for rule in RULES:
      r = calc(
        basic(
          vacationRule=rule,
          lineItems=[base_line(40000), item("net_deduction_advance", -2000, net_deduction=True, taxable=False, avgift=False)],
        )
      )
      assert close_to(r2(r["netSalary"] + r["taxWithheld"] + r["netDeductions"]), r["grossSalary"], 1), rule

  def test_total_employer_cost_is_gross_plus_avgifter_plus_accrual_plus_accrual_avgifter(self) -> None:
    for rule in RULES:
      r = calc(basic(vacationRule=rule, lineItems=[base_line(40000)]))
      expected = r2(r["grossSalary"] + r["avgifterAmount"] + r["vacationAccrual"] + r["vacationAccrualAvgifter"])
      assert close_to(expected, r["totalEmployerCost"], 1), rule

  def test_avgifter_amount_is_avgifter_basis_times_avgifter_rate(self) -> None:
    r = calc(basic(lineItems=[base_line(40000)]))
    assert close_to(r["avgifterAmount"], r["avgifterBasis"] * r["avgifterRate"], 1)

  def test_semesterersattning_never_produces_both_vacation_accrual_and_vacation_compensation(self) -> None:
    r = calc(basic(vacationRule="semesterersattning", lineItems=[base_line(40000)]))
    assert r["vacationAccrual"] == 0
    assert r["vacationCompensation"] > 0


def _rate(income_from: int, income_to: int, **amount: Any) -> dict[str, Any]:
  return {"tableYear": 2026, "tableNumber": 32, "columnNumber": 1, "incomeFrom": income_from, "incomeTo": income_to, **amount}


TABLE_32 = [
  _rate(0, 20000, kind="amount", taxAmount=3000),
  _rate(20001, 30000, kind="amount", taxAmount=5500),
  _rate(30001, 80000, kind="amount", taxAmount=10000),
  _rate(80001, 9999999, kind="percent", taxPercent=35),
]


class TestHardeningTaxTableLookup:
  def test_uses_table_lookup_when_tax_table_number_is_set(self) -> None:
    r = calc(basic(taxTableNumber=32, taxColumn=1, monthlySalary=25000, lineItems=[base_line(25000)]), TABLE_32)
    assert r["taxWithheld"] == 5500

  def test_applies_percent_of_income_brackets_for_salaries_above_the_krona_section(self) -> None:
    r = calc(basic(taxTableNumber=32, taxColumn=1, monthlySalary=100000, lineItems=[base_line(100000)]), TABLE_32)
    assert r["taxWithheld"] == 35000

  def test_semesterersattning_pushes_brutto_into_a_higher_tax_bracket(self) -> None:
    semer = calc(basic(taxTableNumber=32, taxColumn=1, monthlySalary=25000, vacationRule="semesterersattning", lineItems=[base_line(25000)]), TABLE_32)
    assert semer["grossSalary"] == 28000
    assert semer["taxWithheld"] == 5500


def _avgifter(year: int = 2026, config: dict[str, Any] | None = None, **overrides: Any) -> dict[str, Any]:
  return calculate_avgifter_rate(basic(**overrides), config or CONFIG, year)


CONFIG_2027 = {**CONFIG, "configYear": 2027}


class TestCalculateAvgifterRate:
  def test_returns_the_exempt_rate_for_f_skatt_before_age_based_rules(self) -> None:
    result = _avgifter(fSkattStatus="f_skatt", personnummer="mock_senior_person")
    assert (result["rate"], result["amount"], result["basis"], result["category"]) == (0, 0, 0, "exempt")
    assert len(result["steps"]) == 1
    assert matches(result["steps"][0], {"label": "Avgiftskategori", "output": None})

  def test_returns_standard_rate_for_normal_employee(self) -> None:
    result = _avgifter()
    assert (result["rate"], result["category"]) == (0.3142, "standard")

  def test_returns_reduced_rate_for_67_plus_employee(self) -> None:
    result = _avgifter(personnummer="mock_senior_person")
    assert (result["rate"], result["category"]) == (0.1021, "reduced_65plus")

  def test_keeps_the_standard_rate_for_born_1959(self) -> None:
    # "Fyllt 67 vid årets ingång" 2026 = born 1958 or earlier; born 1959 gets the reduced rate from 2027.
    result = _avgifter(personnummer="mock_born_1959")
    assert (result["rate"], result["category"]) == (0.3142, "standard")

  def test_returns_0_percent_for_born_1937_or_earlier(self) -> None:
    result = _avgifter(personnummer="mock_old_person")
    assert (result["rate"], result["category"]) == (0, "exempt")

  def test_marks_an_unreadable_personnummer_instead_of_passing_the_standard_rate_off_as_the_answer(self) -> None:
    assert _avgifter(personnummer="mock_unreadable")["personnummerUnreadable"] is True

  def test_flags_the_whole_result_when_the_personnummer_cannot_be_read_and_only_then(self) -> None:
    assert calc(basic(personnummer="mock_unreadable"))["personnummerUnreadable"] is True
    for personnummer in ("mock_standard", "mock_senior_person", "mock_old_person", "mock_born_2004"):
      assert calc(basic(personnummer=personnummer, paymentDate="2026-05-25"))["personnummerUnreadable"] is False
    # F-skatt needs no age: no personnummer is read, nothing is missing.
    assert calc(basic(fSkattStatus="f_skatt", personnummer="mock_unreadable"))["personnummerUnreadable"] is False

  def test_keeps_the_full_rate_for_a_vaxa_stod_employee_inside_the_window(self) -> None:
    # Lag 2025:1334: växa-stöd is a refund applied for after filing, never a reduced sats.
    result = _avgifter(vaxaStodEligible=True, vaxaStodStart="2025-01-01", vaxaStodEnd="2026-12-31")
    assert (result["rate"], result["category"]) == (0.3142, "standard")


class TestCalculateAvgifterRateYouth:
  """Ungdomsrabatt 2026-2027 (Prop. 2025/26:66): 18 but not 23 at årets ingång, as birth-year cohorts."""

  def test_not_eligible_born_2008_too_young(self) -> None:
    result = _avgifter(personnummer="mock_born_2008", paymentDate="2026-05-25")
    assert (result["category"], result["rate"]) == ("standard", 0.3142)

  def test_eligible_born_2007_lower_boundary(self) -> None:
    result = _avgifter(personnummer="mock_born_2007", paymentDate="2026-05-25")
    assert (result["category"], result["rate"]) == ("youth", 0.2081)

  def test_eligible_born_2003_upper_boundary(self) -> None:
    result = _avgifter(personnummer="mock_born_2003", paymentDate="2026-05-25")
    assert (result["category"], result["rate"]) == ("youth", 0.2081)

  def test_not_eligible_born_2002_just_over(self) -> None:
    # The case Skatteverket's AGI validator rejected: age 23 at year start.
    result = _avgifter(personnummer="mock_born_2002", paymentDate="2026-05-25")
    assert (result["category"], result["rate"]) == ("standard", 0.3142)

  def test_not_eligible_in_cohort_but_paid_march_2026(self) -> None:
    result = _avgifter(personnummer="mock_born_2004", paymentDate="2026-03-15")
    assert (result["category"], result["rate"]) == ("standard", 0.3142)

  def test_not_eligible_in_cohort_but_paid_october_2027(self) -> None:
    result = _avgifter(2027, CONFIG_2027, personnummer="mock_born_2005", paymentDate="2027-10-10")
    assert (result["category"], result["rate"]) == ("standard", 0.3142)

  def test_eligible_payment_exactly_april_1_2026(self) -> None:
    result = _avgifter(personnummer="mock_born_2004", paymentDate="2026-04-01")
    assert (result["category"], result["rate"]) == ("youth", 0.2081)

  def test_eligible_payment_exactly_september_30_2027(self) -> None:
    result = _avgifter(2027, CONFIG_2027, personnummer="mock_born_2005", paymentDate="2027-09-30")
    assert (result["category"], result["rate"]) == ("youth", 0.2081)


class TestCalculateSalaryYouthCap:
  def test_applies_20_81_percent_on_first_25000_and_31_42_percent_on_the_excess(self) -> None:
    result = calc(basic(personnummer="mock_born_2004", paymentDate="2026-06-25", monthlySalary=30000))
    # 25 000 x 0,2081 + 5 000 x 0,3142 = 6 773,50.
    assert close_to(result["avgifterAmount"], 6773.5, 1)
    assert result["avgifterCategory"] == "youth"

  def test_applies_pure_20_81_percent_when_salary_is_at_or_below_the_cap(self) -> None:
    result = calc(basic(personnummer="mock_born_2004", paymentDate="2026-06-25", monthlySalary=20000))
    assert close_to(result["avgifterAmount"], 4162, 1)
    assert result["avgifterCategory"] == "youth"


def vaxa(**overrides: Any) -> dict[str, Any]:
  return basic(
    **{
      "paymentDate": "2026-09-25",
      "employmentStart": "2025-06-01",
      "vaxaStodEligible": True,
      "vaxaStodStart": "2025-06-01",
      "vaxaStodEnd": "2027-05-31",
      **overrides,
    }
  )


def refund_step(result: dict[str, Any]) -> dict[str, Any] | None:
  return step(result, lambda s: s["label"].startswith("Växa-stöd"))


class TestCalculateSalaryVaxaStodIsARefund:
  """Lag 2025:1334: from redovisningsperiod 202601 the AGI carries the full avgifter; the engine notes the refund."""

  def test_declares_the_full_31_42_percent_on_40000_and_notes_a_7423_50_refund_on_the_capped_35000(self) -> None:
    result = calc(vaxa(monthlySalary=40000))
    assert result["avgifterRate"] == 0.3142
    assert result["avgifterCategory"] == "standard"
    assert result["avgifterAmount"] == 12568
    assert result["vaxaStodRefund"] == {"amount": 7423.5}
    assert matches(
      refund_step(result),
      {
        "label": "Växa-stöd: ansök om återbetalning hos Skatteverket",
        "input": {"refund_basis": 35000, "refund_rate": 0.2121, "cap": 35000},
        "output": 7423.5,
      },
    )
    assert result["vacationAccrualAvgifter"] == round_ore_double(result["vacationAccrual"] * 0.3142)
    assert result["totalEmployerCost"] == round_ore_double(result["grossSalary"] + 12568 + result["vacationAccrual"] + result["vacationAccrualAvgifter"])

  def test_refunds_21_21_percent_of_the_whole_underlag_below_the_cap(self) -> None:
    result = calc(vaxa(monthlySalary=30000))
    assert result["avgifterAmount"] == 9426
    assert result["vaxaStodRefund"] == {"amount": 6363}

  def test_keeps_an_open_window_open_until_the_24th_calendar_month(self) -> None:
    inside = calc(vaxa(vaxaStodEnd=None, paymentDate="2027-05-25"))
    assert inside["vaxaStodRefund"] == {"amount": 7423.5}
    after = calc(vaxa(vaxaStodEnd=None, paymentDate="2027-06-25"))
    assert after["avgifterAmount"] == 12568
    assert after["vaxaStodRefund"] is None
    assert refund_step(after) is None

  def test_notes_nothing_outside_the_window_or_when_the_employee_is_not_eligible(self) -> None:
    for input_ in [vaxa(paymentDate="2027-06-25"), vaxa(vaxaStodStart="2026-10-01"), vaxa(vaxaStodEligible=False)]:
      result = calc(input_)
      assert result["avgifterRate"] == 0.3142
      assert result["vaxaStodRefund"] is None
      assert refund_step(result) is None

  def test_keeps_the_youth_rate_and_notes_the_refund_without_an_amount_when_ungdomsrabatt_applies(self) -> None:
    result = calc(vaxa(personnummer="mock_born_2004", monthlySalary=20000))
    assert result["avgifterCategory"] == "youth"
    assert result["avgifterAmount"] == 4162
    assert result["vaxaStodRefund"] == {"amount": None}
    assert matches(refund_step(result), {"output": None})

  def test_states_no_amount_for_an_employment_started_before_2024_05_01(self) -> None:
    result = calc(vaxa(employmentStart="2024-03-01", vaxaStodStart="2024-03-01", paymentDate="2026-02-25"))
    assert result["avgifterAmount"] == 12568
    assert result["vaxaStodRefund"] == {"amount": None}

  def test_notes_nothing_for_a_67_plus_employee_or_an_f_skatt_payee(self) -> None:
    for input_ in [vaxa(personnummer="mock_senior_person"), vaxa(fSkattStatus="f_skatt")]:
      result = calc(input_)
      assert result["vaxaStodRefund"] is None
      assert refund_step(result) is None


class TestCalculateSalaryShiftPremiums:
  def test_treats_ob_weekend_as_an_addition_to_gross_salary(self) -> None:
    result = calc(basic(monthlySalary=40000, lineItems=[base_line(40000), item("ob_weekend", 660, vacation=True)]))
    assert result["grossSalary"] == 40660
    assert result["avgifterBasis"] == 40660

  def test_overtime_50_plus_ob_night_flow_into_additions_step(self) -> None:
    result = calc(basic(monthlySalary=40000, lineItems=[base_line(40000), item("overtime_50", 1500, vacation=True), item("ob_night", 900, vacation=True)]))
    assert result["grossSalary"] == 42400
    assert result["avgifterBasis"] == 42400
    addition = step(result, lambda s: "Tillägg" in s["label"])
    assert addition is not None
    assert addition["output"] == 2400


def bonus(amount: float) -> dict[str, Any]:
  return item("bonus", amount)


def net_deduction(amount: float) -> dict[str, Any]:
  return item("net_deduction_other", amount, taxable=False, avgift=False, net_deduction=True)


def rounding_step(result: dict[str, Any]) -> dict[str, Any] | None:
  return step(result, lambda s: "Öresavrundning" in s["label"])


class TestOresavrundning:
  """roundNetToWholeKrona."""

  def test_is_off_by_default(self) -> None:
    result = calc(basic(fSkattStatus="f_skatt", lineItems=[bonus(0.63)]))
    assert result["netSalary"] == 40000.63
    assert result["netRounding"] == 0
    assert rounding_step(result) is None

  def test_rounds_a_01_net_up_to_the_next_whole_krona(self) -> None:
    result = calc(basic(fSkattStatus="f_skatt", lineItems=[bonus(0.01)], roundNetToWholeKrona=True))
    assert result["netSalary"] == 40001
    assert result["netRounding"] == 0.99

  def test_rounds_a_99_net_up_by_a_single_ore(self) -> None:
    result = calc(basic(fSkattStatus="f_skatt", lineItems=[bonus(0.99)], roundNetToWholeKrona=True))
    assert result["netSalary"] == 40001
    assert result["netRounding"] == 0.01

  def test_leaves_a_whole_krona_net_untouched(self) -> None:
    result = calc(basic(roundNetToWholeKrona=True))
    assert result["netSalary"] == 28000
    assert result["netRounding"] == 0
    assert rounding_step(result) is None

  def test_rounds_only_the_net_gross_tax_and_avgifter_stay_exact(self) -> None:
    # Withholding is whole kronor (SFF 22 kap. 1 §): 40 000,30 - 12 000 = 28 000,30 -> 28 001.
    result = calc(basic(lineItems=[bonus(0.3)], roundNetToWholeKrona=True))
    assert result["grossSalary"] == 40000.3
    assert result["taxWithheld"] == 12000
    assert result["netSalary"] == 28001
    assert result["netRounding"] == 0.7
    assert result["avgifterAmount"] == r2(40000.3 * 0.3142)
    s = rounding_step(result)
    assert s is not None
    assert s["output"] == 28001

  def test_applies_after_nettoloneavdrag(self) -> None:
    result = calc(basic(fSkattStatus="f_skatt", lineItems=[net_deduction(-100.75)], roundNetToWholeKrona=True))
    assert result["netSalary"] == 39900
    assert result["netRounding"] == 0.75

  def test_never_rounds_a_zero_payout(self) -> None:
    result = calc(basic(monthlySalary=0, roundNetToWholeKrona=True))
    assert result["netSalary"] == 0
    assert result["netRounding"] == 0

  def test_keeps_total_employer_cost_on_the_shared_definition(self) -> None:
    # The öre cost is carried by the 3740 ledger line, not the employer cost.
    result = calc(basic(lineItems=[bonus(0.3)], roundNetToWholeKrona=True))
    assert result["netRounding"] > 0
    assert result["totalEmployerCost"] == r2(result["grossSalary"] + result["avgifterAmount"] + result["vacationAccrual"] + result["vacationAccrualAvgifter"])


def _recurring(item_type: str, amount: float) -> dict[str, Any]:
  flags = payslip_line_flags(item_type)
  return {
    "itemType": item_type,
    "amount": amount,
    "isTaxable": flags["is_taxable"],
    "isAvgiftBasis": flags["is_avgift_basis"],
    "isVacationBasis": flags["is_vacation_basis"],
    "isGrossDeduction": flags["is_gross_deduction"],
    "isNetDeduction": flags["is_net_deduction"],
  }


class TestRecurringLineFlagsThroughTheEngine:
  """Regression guard for #2044: the flags payslip_line_flags produces move gross, the tax base and the AGA base."""

  def test_a_recurring_gross_deduction_reduces_gross_tax_base_and_aga_base_not_the_semester_base(self) -> None:
    base = calc(basic())
    with_deduction = calc(basic(lineItems=[_recurring("gross_deduction_other", -500)]))
    assert with_deduction["grossDeductions"] == 500
    assert with_deduction["grossSalary"] == base["grossSalary"] - 500
    assert with_deduction["taxableIncome"] == base["taxableIncome"] - 500
    assert with_deduction["avgifterBasis"] == base["avgifterBasis"] - 500
    assert with_deduction["avgifterAmount"] < base["avgifterAmount"]
    assert with_deduction["vacationAccrual"] == base["vacationAccrual"]

  def test_a_recurring_net_deduction_reduces_only_the_paid_out_net(self) -> None:
    base = calc(basic())
    with_deduction = calc(basic(lineItems=[_recurring("net_deduction_union", -300)]))
    assert with_deduction["grossSalary"] == base["grossSalary"]
    assert with_deduction["taxableIncome"] == base["taxableIncome"]
    assert with_deduction["avgifterBasis"] == base["avgifterBasis"]
    assert with_deduction["netDeductions"] == 300
    assert with_deduction["netSalary"] == base["netSalary"] - 300


def reimbursement(item_type: str, amount: float) -> dict[str, Any]:
  return item(item_type, amount, taxable=False, avgift=False)


class TestKostnadsersattning:
  """#2331: utlägg, skattefritt traktamente and skattefri milersättning ride on the payout only."""

  def test_adds_an_utlagg_line_to_the_net_payout_but_not_to_gross_tax_avgifter_or_vacation(self) -> None:
    base = calc(basic(lineItems=[base_line(40000)]))
    r = calc(basic(lineItems=[base_line(40000), reimbursement("expense_reimbursement", 1234.5)]))
    for key in ("grossSalary", "taxableIncome", "taxWithheld", "avgifterBasis", "avgifterAmount", "vacationAccrual", "totalEmployerCost"):
      assert r[key] == base[key], key
    assert r["taxFreeReimbursements"] == 1234.5
    assert close_to(r["netSalary"], base["netSalary"] + 1234.5, 2)
    assert any(s["label"] == "Kostnadsersättning (skattefri)" for s in r["steps"])

  def test_treats_skattefritt_traktamente_and_skattefri_milersattning_the_same_way(self) -> None:
    r = calc(basic(lineItems=[base_line(40000), reimbursement("traktamente_taxfree", 300), reimbursement("mileage_taxfree", 250)]))
    assert r["grossSalary"] == 40000
    assert r["taxFreeReimbursements"] == 550
    assert r["netSalary"] == 28550

  def test_a_payslip_that_only_repays_utlagg_has_gross_0_tax_0_avgifter_0_and_a_payout_equal_to_the_claims(self) -> None:
    r = calc(basic(monthlySalary=0, lineItems=[reimbursement("expense_reimbursement", 800)]))
    assert (r["grossSalary"], r["taxWithheld"], r["avgifterAmount"], r["netSalary"]) == (0, 0, 0, 800)

  def test_rounds_the_reimbursed_payout_up_to_whole_kronor_when_oresavrundning_is_on(self) -> None:
    r = calc(basic(monthlySalary=0, roundNetToWholeKrona=True, lineItems=[reimbursement("expense_reimbursement", 799.4)]))
    assert r["netSalary"] == 800
    assert r["netRounding"] == 0.6

  def test_reads_a_negative_reimbursement_line_with_its_sign_as_the_voucher_does(self) -> None:
    r = calc(basic(lineItems=[base_line(40000), reimbursement("expense_reimbursement", -100)]))
    assert r["taxFreeReimbursements"] == -100
    assert r["netSalary"] == 27900

  def test_invariant_net_plus_tax_plus_net_deductions_minus_reimbursements_is_gross(self) -> None:
    r = calc(
      basic(
        lineItems=[
          base_line(40000),
          reimbursement("expense_reimbursement", 1234.5),
          item("net_deduction_union", -300, net_deduction=True, taxable=False, avgift=False),
        ]
      )
    )
    assert close_to(r["netSalary"] + r["taxWithheld"] + r["netDeductions"] - r["taxFreeReimbursements"], r["grossSalary"], 2)


class TestKostnadsersattningAboveTheSchablon:
  @pytest.mark.parametrize("item_type", ["traktamente_taxable", "mileage_taxable"])
  def test_adds_to_gross_tax_and_avgifter_but_not_to_the_vacation_basis(self, item_type: str) -> None:
    base = calc(basic(lineItems=[base_line(40000)]))
    r = calc(basic(lineItems=[base_line(40000), item(item_type, 500)]))
    assert r["grossSalary"] == 40500
    assert r["taxableIncome"] == base["taxableIncome"] + 500
    assert r["taxWithheld"] > base["taxWithheld"]
    assert r["avgifterBasis"] == base["avgifterBasis"] + 500
    assert r["avgifterAmount"] > base["avgifterAmount"]
    assert r["vacationAccrual"] == base["vacationAccrual"]
    assert r["taxFreeReimbursements"] == 0
    assert close_to(r["netSalary"] + r["taxWithheld"], r["grossSalary"], 2)


ZERO_INCOME_RATES = [{"tableYear": 2026, "tableNumber": 33, "columnNumber": 1, "incomeFrom": 0, "incomeTo": 2000, "kind": "amount", "taxAmount": 0}]


def one_off(**over: Any) -> dict[str, Any]:
  return {**item("bonus", 2500, oneOffTaxPercent=20), **over}


class TestCalculationPolicyDefaultsAreANoOp:
  def test_produces_the_identical_result_with_the_default_policy_on_a_mixed_payslip(self) -> None:
    input_ = basic(
      taxTableNumber=33,
      roundNetToWholeKrona=True,
      monthlySalary=40000.49,
      employmentStart="2026-04-15",
      periodStart="2026-04-01",
      periodEnd="2026-04-30",
      lineItems=[one_off(oneOffTaxPercent=None, amount=1500), item("vab", -1500, vacation=True, gross_deduction=True)],
    )
    plain = calc(input_, ZERO_INCOME_RATES)
    with_defaults = calc({**input_, "calculationPolicy": DEFAULT_SALARY_CALCULATION_POLICY}, ZERO_INCOME_RATES)
    assert with_defaults == plain


class TestCalculationPolicyEngangsskatt:
  """one_off_tax_percent."""

  def test_keeps_a_one_off_amount_outside_the_monthly_table_and_taxes_it_at_its_flat_rate(self) -> None:
    result = calc(basic(monthlySalary=0, taxTableNumber=33, lineItems=[one_off()]), ZERO_INCOME_RATES)
    assert result["grossSalary"] == 2500
    assert result["taxWithheld"] == 500
    assert result["netSalary"] == 2000
    assert matches(step(result, lambda s: s["label"] == "Engångsskatt (20 %)"), {"input": {"basis": 2500, "percent": 20}, "output": 500})
    # The table step saw the regular part only.
    table = step(result, lambda s: s["label"].startswith("Skatteavdrag (tabell"))
    assert table is not None
    assert table["input"]["taxable_income"] == 0

  def test_drops_the_ore_by_statute_and_rounds_to_nearest_only_under_one_off_tax_rounding_nearest(self) -> None:
    input_ = basic(monthlySalary=0, taxTableNumber=33, lineItems=[one_off(itemType="semesterersattning", amount=1001.99, oneOffTaxPercent=32)])
    assert calc(input_, ZERO_INCOME_RATES)["taxWithheld"] == 320
    nearest = {**input_, "calculationPolicy": parse_policy({"one_off_tax_rounding": "nearest"})}
    assert calc(nearest, ZERO_INCOME_RATES)["taxWithheld"] == 321

  def test_groups_equal_percentages_before_dropping_the_ore(self) -> None:
    line = one_off(amount=2, oneOffTaxPercent=34)
    result = calc(basic(monthlySalary=0, taxTableNumber=33, lineItems=[line, line]), ZERO_INCOME_RATES)
    assert result["taxWithheld"] == 1
    assert len([s for s in result["steps"] if s["label"].startswith("Engångsskatt")]) == 1

  def test_lets_a_valid_jamkning_decision_govern_the_one_off_amount_too(self) -> None:
    result = calc(
      basic(monthlySalary=0, taxTableNumber=33, jamkningPercentage=15, jamkningValidFrom="2026-01-01", jamkningValidTo="2026-12-31", lineItems=[one_off()])
    )
    assert result["taxWithheld"] == 375
    assert not any(s["label"].startswith("Engångsskatt") for s in result["steps"])

  def test_refuses_a_percentage_on_a_benefit_a_deduction_or_a_non_taxable_row(self) -> None:
    for line in [one_off(itemType="benefit_car"), one_off(isNetDeduction=True), one_off(isTaxable=False)]:
      with pytest.raises(ValueError, match="Engångsskatt"):
        calc(basic(lineItems=[line]))


class TestCalculationPolicySignedTaxableAdditions:
  @pytest.mark.parametrize("item_type", ["other", "correction", "semesterersattning"])
  def test_pays_a_signed_taxable_row_into_gross(self, item_type: str) -> None:
    line = one_off(itemType=item_type, amount=1500, oneOffTaxPercent=None)
    result = calc(basic(lineItems=[line, {**line, "amount": -300}]))
    assert result["grossSalary"] == 41200
    assert result["netSalary"] == 28840

  def test_does_not_turn_a_gross_deduction_or_a_non_taxable_row_into_an_addition(self) -> None:
    deduction = one_off(itemType="other", amount=-1500, oneOffTaxPercent=None, isGrossDeduction=True)
    informational = one_off(itemType="other", amount=9999, oneOffTaxPercent=None, isTaxable=False)
    result = calc(basic(lineItems=[deduction, informational]))
    assert result["grossSalary"] == 38500
    assert result["grossDeductions"] == 1500

  def test_never_earns_semesterersattning_or_vacation_accrual_on_a_manual_semesterersattning_payment(self) -> None:
    manual = one_off(itemType="semesterersattning", amount=2500, oneOffTaxPercent=None, isVacationBasis=True)
    paid_out = calc(basic(vacationRule="semesterersattning", lineItems=[manual]))
    assert paid_out["vacationCompensation"] == 4800
    assert paid_out["grossSalary"] == 47300
    accrued = calc(basic(lineItems=[manual]))
    assert accrued["vacationAccrual"] == 4800
    assert accrued["grossSalary"] == 42500


class TestCalculationPolicyNetRoundingNearest:
  @pytest.mark.parametrize(("salary", "expected_net", "rounding"), [(40000.49, 40000, -0.49), (40000.5, 40001, 0.5)])
  def test_rounds_to_the_nearest_krona_and_reports_the_signed_difference(self, salary: float, expected_net: float, rounding: float) -> None:
    result = calc(basic(monthlySalary=salary, fSkattStatus="f_skatt", roundNetToWholeKrona=True, calculationPolicy=parse_policy({"net_rounding": "nearest"})))
    assert result["netSalary"] == expected_net
    assert result["netRounding"] == rounding
    assert result["grossSalary"] == salary
    assert any(s["label"] == "Öresavrundning (närmaste hela krona)" for s in result["steps"])

  def test_still_rounds_up_under_the_default(self) -> None:
    result = calc(basic(monthlySalary=40000.49, fSkattStatus="f_skatt", roundNetToWholeKrona=True))
    assert result["netSalary"] == 40001
    assert result["netRounding"] == 0.51


class TestCalculationPolicyPartialMonthAnnualCalendarDays:
  def test_prorates_a_mid_month_start_by_rounded_calendar_day_rate_only_when_selected(self) -> None:
    input_ = basic(monthlySalary=42000, fSkattStatus="f_skatt", employmentStart="2037-08-10", periodStart="2037-08-01", periodEnd="2037-08-31")
    assert calc(input_)["grossSalary"] == 32000
    calendar = calc({**input_, "calculationPolicy": parse_policy({"partial_month": "annual_calendar_days"})})
    assert calendar["grossSalary"] == 30378.04
    assert matches(
      calendar["steps"][0],
      {
        "label": "Grundlön (proportionerad anställningsperiod)",
        "input": {"calendar_days": 22, "overlap_start": "2037-08-10", "overlap_end": "2037-08-31"},
        "output": 30378.04,
      },
    )


# Table 33 column 1 around the reported payslip's gross; zero tax in the bottom bracket, so a benefit-only payslip has
# no statutory tax.
TABLE_33 = [
  {"tableYear": 2026, "tableNumber": 33, "columnNumber": 1, "incomeFrom": lo, "incomeTo": hi, "kind": "amount", "taxAmount": tax}
  for lo, hi, tax in ((0, 5000, 0), (5001, 26000, 4000), (26001, 26200, 5217), (26201, 9999999, 8000))
]


def _extra(**overrides: Any) -> dict[str, Any]:
  return calc(basic(**{"taxTableNumber": 33, "taxColumn": 1, "monthlySalary": 26161.27, **overrides}), TABLE_33)


def _extra_step(result: dict[str, Any]) -> dict[str, Any] | None:
  return step(result, lambda s: s["label"] == "Extra skatteavdrag (begärt)")


class TestForhojtSkatteavdrag:
  """SFL 11 kap. 22 §."""

  def test_withholds_45_percent_in_total_on_the_reported_payslips_figures(self) -> None:
    r = _extra(extraTaxPercentage=45)
    assert (r["grossSalary"], r["taxWithheld"], r["extraTaxWithheld"], r["netSalary"]) == (26161.27, 11772, 6555, 14389.27)
    assert matches(_extra_step(r), {"output": 6555})
    # The statutory row still shows the table tax; the extra is its own row.
    assert matches(step(r, lambda s: s["label"].startswith("Skatteavdrag (tabell")), {"output": 5217})

  def test_adds_the_kronor_form_on_top_of_the_table_tax(self) -> None:
    r = _extra(extraTaxAmount=500)
    assert (r["taxWithheld"], r["extraTaxWithheld"], r["netSalary"]) == (5717, 500, 20444.27)

  def test_withholds_the_table_tax_only_when_the_percentage_is_below_it(self) -> None:
    r = _extra(extraTaxPercentage=15)
    assert (r["taxWithheld"], r["extraTaxWithheld"]) == (5217, 0)
    assert matches(_extra_step(r), {"output": 0})

  def test_leaves_the_breakdown_untouched_when_nothing_is_requested(self) -> None:
    r = _extra()
    assert (r["taxWithheld"], r["extraTaxWithheld"]) == (5217, 0)
    assert _extra_step(r) is None

  def test_with_engangsskatt_adds_the_kronor_form_once(self) -> None:
    r = _extra(extraTaxAmount=500, lineItems=[one_off()])
    # 5 217 table + 500 engångsskatt + 500 extra.
    assert (r["taxWithheld"], r["extraTaxWithheld"]) == (6217, 500)

  def test_with_engangsskatt_applies_the_percentage_to_the_whole_income(self) -> None:
    r = _extra(extraTaxPercentage=45, lineItems=[one_off()])
    # 45 % of 28 661,27 = 12 897; statutory 5 217 + 500 = 5 717.
    assert (r["taxWithheld"], r["extraTaxWithheld"]) == (12897, 7180)

  JAMKNING: dict[str, Any] = {"jamkningPercentage": 20, "jamkningValidFrom": "2026-01-01", "jamkningValidTo": "2026-12-31"}

  def test_with_jamkning_adds_the_kronor_form_on_top_of_the_jamkning_tax(self) -> None:
    r = _extra(**self.JAMKNING, extraTaxAmount=400)
    # 20 % of 26 161,27 = 5 232.
    assert (r["taxWithheld"], r["extraTaxWithheld"]) == (5632, 400)

  def test_with_jamkning_tops_the_tax_up_to_the_requested_percentage(self) -> None:
    r = _extra(**self.JAMKNING, extraTaxPercentage=45)
    assert (r["taxWithheld"], r["extraTaxWithheld"]) == (11772, 6540)

  @pytest.mark.parametrize(
    ("overrides", "statutory"),
    [({"fSkattStatus": "f_skatt"}, 0), ({"isSidoinkomst": True}, 7848), ({"fSkattStatus": "not_verified"}, 7848), ({"taxTableNumber": None}, 7848)],
    ids=["F-skatt", "sidoinkomst", "unverified", "no tax table"],
  )
  def test_does_not_apply_and_the_row_says_so(self, overrides: dict[str, Any], statutory: int) -> None:
    r = _extra(**overrides, extraTaxAmount=500)
    assert (r["taxWithheld"], r["extraTaxWithheld"]) == (statutory, 0)
    assert matches(_extra_step(r), {"output": 0})

  def test_caps_the_extra_at_the_cash_left_after_the_table_tax_and_the_net_deductions(self) -> None:
    advance = item("net_deduction_advance", -18000, taxable=False, avgift=False, net_deduction=True)
    r = _extra(extraTaxAmount=5000, lineItems=[advance])
    # 26 161 - 18 000 - 5 217 = 2 944 kr of cash left.
    assert (r["extraTaxWithheld"], r["taxWithheld"], r["netSalary"]) == (2944, 8161, 0.27)

  def test_withholds_nothing_extra_without_cash_pay(self) -> None:
    r = _extra(monthlySalary=0, extraTaxPercentage=45, lineItems=[item("benefit_meals", 3000)])
    assert (r["grossSalary"], r["taxWithheld"], r["extraTaxWithheld"]) == (0, 0, 0)


def _day(absence_date: str, absence_type: str, hours: float = 8) -> dict[str, Any]:
  return {"absence_date": absence_date, "absence_type": absence_type, "hours": hours}


def _derived(period_days: list[dict[str, Any]], **over: Any) -> dict[str, Any]:
  params = {"monthly_salary": 30000, "lookback_sick_dates": [], "vab_days_ytd": 0, "parental_days_pregnancy_ytd": 0, **over}
  return derive_absence_line_items(payroll_config=CONFIG, period_days=period_days, **params)


def _engine_lines(derived: dict[str, Any]) -> list[dict[str, Any]]:
  return [
    item(
      li["item_type"],
      li["amount"],
      taxable=li["is_taxable"],
      avgift=li["is_avgift_basis"],
      vacation=li["is_vacation_basis"],
      gross_deduction=li["is_gross_deduction"],
    )
    for li in derived["lineItems"]
  ]


ABSENCE_STEP = "Semesterlönegrundande frånvaro"


class TestProcentregelnBaseWithAbsenceMonthlyPay:
  """Semesterlagen 16 b § (#60 C): the pay for a qualifying day stays in the base, absence that does not qualify lowers
  it. The real absence derivation feeds the engine, as run_calculation does. 30 000 kr a month."""

  def month(self, period_days: list[dict[str, Any]], vacation_rule: str = "procentregeln", **over: Any) -> dict[str, Any]:
    derived = _derived(period_days, **over)
    lines = [base_line(30000), *_engine_lines(derived)]
    return calc(basic(monthlySalary=30000, vacationRule=vacation_rule, lineItems=lines, qualifyingAbsenceHours=derived["qualifyingAbsenceHours"] or None))

  def test_keeps_the_full_salary_in_the_base_for_vab_within_the_cap(self) -> None:
    r = self.month([_day("2026-04-10", "vab")], vab_days_ytd=10)
    assert (r["grossSalary"], r["vacationAccrual"]) == (28571.43, 3600)
    assert matches(step(r, lambda s: s["label"].startswith("Semesteravsättning")), {"input": {"vacation_basis": 30000}})

  def test_lowers_the_base_for_vab_past_the_cap(self) -> None:
    assert self.month([_day("2026-04-10", "vab")], vab_days_ytd=120)["vacationAccrual"] == round_ore_double(28571.43 * 0.12)

  def test_lowers_the_base_for_unpaid_leave(self) -> None:
    r = self.month([_day("2026-04-10", "unpaid_leave")])
    assert (r["grossSalary"], r["vacationAccrual"]) == (28571.43, round_ore_double(28571.43 * 0.12))

  def test_keeps_the_full_salary_in_the_base_for_sick_days_karens_and_day_15_plus_included(self) -> None:
    r = self.month([_day(f"2026-04-{6 + i:02d}", "sick") for i in range(16)])
    assert r["grossSalary"] < 30000
    assert r["vacationAccrual"] == 3600

  def test_keeps_parental_leave_within_the_cap_and_lowers_the_base_for_the_dates_past_it(self) -> None:
    leave = [_day("2026-04-10", "parental")]
    assert self.month(leave, parental_days_pregnancy_ytd=0)["vacationAccrual"] == 3600
    assert self.month(leave, parental_days_pregnancy_ytd=120)["vacationAccrual"] == round_ore_double(28571.43 * 0.12)

  def test_gives_semesterersattning_the_same_base(self) -> None:
    vab = self.month([_day("2026-04-10", "vab")], "semesterersattning")
    unpaid = self.month([_day("2026-04-10", "unpaid_leave")], "semesterersattning")
    assert (vab["vacationCompensation"], vab["vacationAccrual"]) == (3600, 0)
    assert unpaid["vacationCompensation"] == round_ore_double(28571.43 * 0.12)

  def test_adds_no_breakdown_step(self) -> None:
    assert step(self.month([_day("2026-04-10", "vab")]), lambda s: s["label"].startswith(ABSENCE_STEP)) is None
    # A caller passing hours for monthly pay changes nothing either.
    with_hours = calc(basic(monthlySalary=30000, lineItems=[base_line(30000)], qualifyingAbsenceHours=40))
    assert with_hours["vacationAccrual"] == 3600
    assert step(with_hours, lambda s: s["label"].startswith(ABSENCE_STEP)) is None


class TestProcentregelnBaseWithAbsenceHourlyPay:
  """200 kr/h, 120 worked hours = 24 000 kr."""

  SICK_3 = (_day("2026-04-06", "sick"), _day("2026-04-07", "sick"), _day("2026-04-08", "sick"))
  HOURLY: dict[str, Any] = {"salaryType": "hourly", "monthlySalary": 0, "hourlyRate": 200, "hoursWorked": 120}

  def month(self, *period_days: dict[str, Any], vacation_rule: str = "procentregeln", **over: Any) -> dict[str, Any]:
    params = {"monthly_salary": 0, "salary_type": "hourly", "hourly_rate": 200, "hours_per_day": 8, "hours_per_week": 40, "workdays_per_week": 5, **over}
    derived = _derived(list(period_days), **params)
    lines = [base_line(24000, "hourly_salary"), *_engine_lines(derived)]
    return calc(basic(**self.HOURLY, vacationRule=vacation_rule, lineItems=lines, qualifyingAbsenceHours=derived["qualifyingAbsenceHours"] or None))

  def test_puts_the_hours_at_full_timlon_in_the_base_not_the_80_percent_sjuklon(self) -> None:
    r = self.month(*self.SICK_3)
    # Paid: 24 000 + 3 840 sjuklön - 1 280 karens. Base: 24 000 + 24 h x 200.
    assert r["grossSalary"] == 26560
    assert r["vacationAccrual"] == round_ore_double(28800 * 0.12)
    absence = step(r, lambda s: s["label"] == "Semesterlönegrundande frånvaro (Semesterlagen 16 b §)")
    assert matches(absence, {"input": {"hourly_rate": 200, "hours": 24}, "output": 4800})
    assert r["vacationAccrual"] != round_ore_double(27840 * 0.12)

  def test_adds_the_vab_hours_within_the_cap_and_nothing_past_it(self) -> None:
    vab = _day("2026-04-10", "vab", 6)
    assert self.month(vab)["vacationAccrual"] == round_ore_double(25200 * 0.12)
    assert self.month(vab, vab_days_ytd=120)["vacationAccrual"] == 2880

  def test_adds_the_parental_hours_within_the_cap(self) -> None:
    assert self.month(_day("2026-04-10", "parental"))["vacationAccrual"] == round_ore_double(25600 * 0.12)

  def test_adds_nothing_for_unpaid_leave(self) -> None:
    r = self.month(_day("2026-04-10", "unpaid_leave"))
    assert r["vacationAccrual"] == 2880
    assert step(r, lambda s: s["label"].startswith(ABSENCE_STEP)) is None

  def test_gives_semesterersattning_the_same_base_with_the_step_before_it(self) -> None:
    r = self.month(*self.SICK_3, vacation_rule="semesterersattning")
    assert r["vacationCompensation"] == round_ore_double(28800 * 0.12)
    labels = [s["label"] for s in r["steps"]]
    paid = next(i for i, label in enumerate(labels) if label.startswith("Semesterersättning ("))
    assert labels[paid - 1] == "Semesterlönegrundande frånvaro (Semesterlagen 16 b §)"

  def test_leaves_sammaloneregeln_and_no_vacation_rule_untouched(self) -> None:
    none = self.month(*self.SICK_3, vacation_rule="none")
    assert none["vacationAccrual"] == 0
    for r in (none, self.month(*self.SICK_3, vacation_rule="sammaloneregeln")):
      assert step(r, lambda s: s["label"].startswith(ABSENCE_STEP)) is None

  def test_reads_exactly_as_before_without_absence(self) -> None:
    without = self.month()
    assert without == calc(basic(**self.HOURLY, lineItems=[base_line(24000, "hourly_salary")]))
    assert without["vacationAccrual"] == 2880
