"""Port of src/lib/reports/ink2/__tests__/periodiseringsfond-uppraekning.test.ts (14 cases)."""

from decimal import Decimal

from api.tax.ink2.periodiseringsfond_uppraekning import (
  FondMovement,
  FondUppraekningRow,
  PeriodiseringsfondUppraekning,
  compute_periodiseringsfond_uppraekning,
  fond_movements_from_trial_balance,
  has_fond_reversal,
  tax_year_start_for,
  uplift_percent_for_tax_year_start,
)
from api.tests.tax.ink2_trial_balance import money, trial_balance_row

CALENDAR_2025 = "2025-01-01"


def fund(account_number: str, opening: float, closing: float) -> FondMovement:
  return FondMovement(account_number, money(opening), money(closing))


def compute(*funds: FondMovement, start: str = CALENDAR_2025, years: tuple[tuple[str, str], ...] = ()) -> PeriodiseringsfondUppraekning:
  return compute_periodiseringsfond_uppraekning(funds=funds, period_start=start, fiscal_years=years)


class TestUpliftPercentForTaxYearStart:
  """Skatteverket, Periodiseringsfond for aktiebolag."""

  def test_is_6_percent_before_2019_4_percent_for_2019_and_2020_nothing_after(self) -> None:
    starts = ["2018-12-31", "2018-07-01", "2019-01-01", "2020-12-31", "2021-01-01"]
    assert [uplift_percent_for_tax_year_start(start) for start in starts] == [6, 6, 4, 4, 0]


class TestTaxYearStartFor:
  def test_reads_the_rakenskapsar_in_the_books_that_ends_in_the_cohort_year(self) -> None:
    years = [("2018-07-01", "2019-06-30"), ("2019-07-01", "2020-06-30")]
    assert tax_year_start_for(2019, years, "2025-07-01") == "2018-07-01"

  def test_assumes_a_calendar_year_for_a_calendar_year_company_with_no_older_years_in_the_books(self) -> None:
    assert tax_year_start_for(2019, [], CALENDAR_2025) == "2019-01-01"

  def test_assumes_the_current_layout_for_a_brutet_ar_when_both_readings_give_the_same_rate(self) -> None:
    # 2019-07-01 and 2020-01-01 are both in the 104 % band.
    assert tax_year_start_for(2020, [], "2025-07-01") == "2019-07-01"

  def test_refuses_a_brutet_ar_whose_two_readings_give_different_rates(self) -> None:
    # 2020-07-01 is 104 %, 2021-01-01 is 100 %.
    assert tax_year_start_for(2021, [], "2025-07-01") == ["2020-07-01", "2021-01-01"]


class TestComputePeriodiseringsfondUppraekning:
  """INK2S 4.6d."""

  def test_files_only_the_uppraknade_part_skatteverkets_example_gives_2_400_kr(self) -> None:
    # (10 000 + 50 000) x 104 % + 40 000 = 102 400; 2 400 on 4.6d.
    result = compute(fund("2129", 10_000, 0), fund("2120", 50_000, 0), fund("2121", 40_000, 0))
    assert (result.amount, result.reversed, result.warnings) == (2_400, 100_000, [])

  def test_takes_6_percent_on_a_fond_set_aside_for_a_beskattningsar_that_began_in_2018(self) -> None:
    result = compute(fund("2129", 80_000, 0), start="2024-07-01", years=(("2018-07-01", "2019-06-30"), ("2024-07-01", "2025-06-30")))
    assert result.amount == 4_800
    assert result.rows == [FondUppraekningRow("2129", 2019, "2018-07-01", Decimal(80_000), 6)]

  def test_drops_the_ore_of_the_uppraekning(self) -> None:
    # 12 345,67 x 4 % = 493,8268
    assert compute(fund("2120", 12_345.67, 0)).amount == 493

  def test_takes_the_oldest_fond_first_whatever_fond_the_booking_used_and_says_so(self) -> None:
    result = compute(fund("2120", 30_000, 30_000), fund("2122", 50_000, 0))
    # 30 000 from the 2020 fond at 4 %, 20 000 from the 2022 fond at 0 %.
    assert result.amount == 1_200
    [warning] = result.warnings
    assert "äldsta fonden först" in warning

  def test_declares_nothing_when_no_fond_was_aterford_and_ignores_a_fond_set_aside_this_year(self) -> None:
    result = compute(fund("2120", 30_000, 30_000), fund("2125", 0, 40_000))
    assert result == PeriodiseringsfondUppraekning(amount=0, reversed=0, rows=[], warnings=[])

  def test_leaves_4_6d_to_the_user_when_a_held_fond_names_no_year(self) -> None:
    result = compute(fund("2110", 25_000, 25_000), fund("2121", 40_000, 0))
    assert result.amount == 0
    assert "konto 2110 saknar avsättningsår" in result.warnings[0]
    assert "punkt 4.6d" in result.warnings[0]

  def test_leaves_4_6d_to_the_user_for_a_year_that_began_before_2021(self) -> None:
    result = compute(fund("2129", 10_000, 0), start="2020-07-01")
    assert result.amount == 0
    assert "före 2021" in result.warnings[0]

  def test_leaves_4_6d_to_the_user_when_the_fond_year_cannot_be_told(self) -> None:
    result = compute(fund("2121", 40_000, 0), start="2025-07-01")
    assert result.amount == 0
    assert "2020-07-01 eller 2021-01-01" in result.warnings[0]


class TestFondMovementsFromTrialBalance:
  def test_reads_the_fond_accounts_credit_positive_and_skips_every_other_account(self) -> None:
    movements = fond_movements_from_trial_balance([trial_balance_row("2129", money(60_000)), trial_balance_row("2081", money(25_000), money(25_000))])
    assert movements == [fund("2129", 60_000, 0)]
    assert has_fond_reversal(movements) is True
    assert has_fond_reversal([fund("2125", 0, 10_000)]) is False
