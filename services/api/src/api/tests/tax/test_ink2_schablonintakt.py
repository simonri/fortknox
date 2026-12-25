"""Port of src/lib/reports/ink2/__tests__/schablonintakt.test.ts (14 cases, 32 with their tables): INK2S 4.6a."""

import re
from typing import Any

import pytest
from api.tax.ink2.schablonintakt import PeriodiseringsfondSchablonintakt, compute_periodiseringsfond_schablonintakt, whole_months_in_tax_year
from api.tests.tax.ink2_trial_balance import money, trial_balance_row

NONE = PeriodiseringsfondSchablonintakt(amount=0, opening_fonder=0, warnings=[])


def fond(account_number: str, opening: float, closing: float | None = None) -> dict[str, Any]:
  """A trial balance row from credit-positive opening and closing balances."""
  return trial_balance_row(account_number, money(opening), money(opening if closing is None else closing))


def compute(*rows: dict[str, Any], year: int | None = None, start: str = "", end: str = "") -> PeriodiseringsfondSchablonintakt:
  """Over the calendar `year`, or `start` to `end`."""
  return compute_periodiseringsfond_schablonintakt(list(rows), f"{year}-01-01" if year else start, f"{year}-12-31" if year else end)


class TestComputePeriodiseringsfondSchablonintakt:
  def test_is_statslanerantan_30_november_the_year_before_on_the_fonder_at_the_start_of_the_year(self) -> None:
    for year, expected in ((2024, 2_620), (2025, 1_960), (2026, 2_550)):
      assert compute(fond("2120", 100_000), year=year) == PeriodiseringsfondSchablonintakt(expected, 100_000, [])

  # The six check values of the rule: 400 000 kr of fonder at the start of the year (IL 30 kap. 6 a §; the first is
  # Skatteverket's own example).
  @pytest.mark.parametrize(
    ("start", "end", "expected"),
    [
      pytest.param("2025-01-01", "2025-12-31", 7_840, id="a calendar year closing 2025: 1,96 %"),
      pytest.param("2024-07-01", "2025-06-30", 7_840, id="a brutet year closing 2025: the same 1,96 %"),
      pytest.param("2025-03-01", "2026-02-28", 10_200, id="a brutet year closing 2026: 2,55 %, whatever year it started in"),
      pytest.param("2025-07-01", "2026-12-31", 15_300, id="an 18-month year closing 2026: 2,55 % x 18/12"),
      pytest.param("2026-01-01", "2026-06-30", 5_100, id="a 6-month year closing 2026: 2,55 % x 6/12"),
      pytest.param("2022-01-01", "2022-12-31", 2_000, id="a calendar year closing 2022: the 0,50 % floor"),
    ],
  )
  def test_400_000_kr_of_fonder(self, start: str, end: str, expected: int) -> None:
    result = compute(fond("2120", 400_000), start=start, end=end)
    assert (result.amount, result.opening_fonder) == (expected, 400_000)

  def test_says_so_when_the_amount_was_adjusted_for_a_year_that_is_not_twelve_months_and_only_then(self) -> None:
    fonder = fond("2120", 400_000)
    assert compute(fonder, start="2025-03-01", end="2026-02-28").warnings == []
    [long] = compute(fonder, start="2025-07-01", end="2026-12-31").warnings
    assert "punkt 4.6a är justerad för ett räkenskapsår på 18 månader (18/12" in long
    [short] = compute(fonder, start="2026-01-01", end="2026-06-30").warnings
    assert "6 månader (6/12" in short

  def test_floors_the_rate_at_0_5_percent(self) -> None:
    assert compute(fond("2120", 100_000), year=2021).amount == 500

  def test_drops_the_ore_instead_of_rounding(self) -> None:
    # 17 399 x 2,55 % = 443,67
    assert compute(fond("2126", 17_399), year=2026).amount == 443
    # Half a year of it: 221,83
    assert compute(fond("2126", 17_399), start="2026-01-01", end="2026-06-30").amount == 221
    # An exact result stays exact: 2 000 x 0,5 % x 6/12 = 5, never 4.
    assert compute(fond("2126", 2_000), start="2022-01-01", end="2022-06-30").amount == 5

  def test_sums_every_fond_account_ink2r_2_29_reports_2110_2139_and_nothing_else(self) -> None:
    result = compute(
      fond("2110", 10_000),
      fond("2123", 40_000),
      fond("2135", 50_000),
      fond("2150", 300_000),  # ackumulerade överavskrivningar: not a fond
      fond("2099", 900_000),
      year=2025,
    )
    assert (result.opening_fonder, result.amount) == (100_000, 1_960)

  def test_uses_the_opening_balance_a_fond_aterford_during_the_year_counts_in_full_one_avsatt_this_year_not_at_all(self) -> None:
    result = compute(fond("2120", 100_000, 0), fond("2125", 0, 250_000), year=2025)
    assert (result.opening_fonder, result.amount) == (100_000, 1_960)

  def test_is_silent_when_no_fond_was_open_at_the_start_of_the_year_whatever_the_year_looks_like(self) -> None:
    assert compute(fond("2125", 0, 250_000), year=2025) == NONE
    assert compute(start="2025-03-01", end="2026-02-28") == NONE
    # A year with no rate in the table must not warn a company without fonder.
    assert compute(year=2019) == NONE

  @pytest.mark.parametrize(
    ("start", "end"),
    [
      pytest.param("2025-03-15", "2026-03-14", id="a year that starts mid-month"),
      pytest.param("2025-01-01", "2025-12-15", id="a year that ends mid-month"),
      pytest.param("2023-03-01", "2024-02-28", id="a year that ends the day before a leap day"),
      pytest.param("2024-06-01", "2025-12-31", id="a year longer than 18 months"),
    ],
  )
  def test_computes_nothing_and_names_the_base(self, start: str, end: str) -> None:
    result = compute(fond("2126", 17_000), start=start, end=end)
    assert (result.amount, result.opening_fonder) == (0, 17_000)
    [warning] = result.warnings
    assert "17000 kr vid beskattningsårets ingång" in warning
    assert "börjar den första dagen i en månad, slutar den sista dagen i en månad" in warning
    assert "punkt 4.6a i Skatteverkets e-tjänst" in warning

  def test_computes_nothing_when_statslanerantan_for_the_closing_year_is_not_in_the_table_and_names_it(self) -> None:
    # A brutet year closing 2027 needs the rate of 30 November 2026.
    result = compute(fond("2120", 100_000), start="2026-05-01", end="2027-04-30")
    assert (result.amount, result.opening_fonder) == (0, 100_000)
    [warning] = result.warnings
    assert "100000 kr vid beskattningsårets ingång, men statslåneräntan den 30 november 2026" in warning
    assert "slutar 2027, är inte inlagd" in warning
    assert "punkt 4.6a i Skatteverkets e-tjänst" in warning

  def test_computes_nothing_for_a_year_that_started_before_2019_when_the_rule_was_another(self) -> None:
    result = compute(fond("2120", 100_000), start="2018-09-01", end="2020-01-31")
    assert result.amount == 0
    assert re.search(r"100000 kr vid beskattningsårets ingång.*börjat före 2019", result.warnings[0])

  def test_computes_nothing_when_a_fond_account_opens_with_a_debit_balance(self) -> None:
    result = compute(fond("2120", 100_000), fond("2121", -30_000), year=2025)
    assert result.amount == 0
    [warning] = result.warnings
    assert re.search(r"Konto 2121 .*ingående debetsaldo", warning)


class TestWholeMonthsInTaxYear:
  @pytest.mark.parametrize(
    ("start", "end", "months"),
    [
      ("2025-01-01", "2025-12-31", 12),
      ("2025-03-01", "2026-02-28", 12),
      ("2023-03-01", "2024-02-29", 12),
      ("2025-07-01", "2026-12-31", 18),
      ("2026-01-01", "2026-06-30", 6),
      ("2026-04-01", "2026-04-30", 1),
    ],
  )
  def test_is_whole_months(self, start: str, end: str, months: int) -> None:
    assert whole_months_in_tax_year(start, end) == months

  @pytest.mark.parametrize(
    ("start", "end"),
    [
      ("2025-01-02", "2025-12-31"),
      ("2025-01-01", "2025-12-30"),
      ("2023-03-01", "2024-02-28"),
      ("2024-06-01", "2025-12-31"),  # 19 months
      ("2025-12-01", "2025-11-30"),  # ends before it starts
      ("2025-1-1", "2025-12-31"),
    ],
  )
  def test_is_not_a_year_of_whole_months(self, start: str, end: str) -> None:
    assert whole_months_in_tax_year(start, end) is None
