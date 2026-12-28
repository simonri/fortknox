"""Ports of src/lib/budgets/__tests__/copy.test.ts and spread.test.ts."""

from decimal import Decimal as D

import pytest
from api.money import Number
from api.reports.budget_copy import AccountMonthAmount, copy_actuals_to_months
from api.reports.budget_months import fiscal_year_months
from api.reports.budget_spread import MonthAmount, profile_from_actuals, spread_by_profile, spread_evenly

YEAR_2027 = fiscal_year_months("2027-01-01", "2027-12-31")


def actual(account: str, month: str, amount: Number) -> AccountMonthAmount:
  return {"account_number": account, "month": month, "amount": D(str(amount))}


def profile(**amounts: Number) -> dict[str, D]:
  """m2026_06=-300: a profile from one account's actuals."""
  return profile_from_actuals([{"month": name[1:].replace("_", "-"), "amount": D(str(amount))} for name, amount in amounts.items()])


def by_month(cells: list[AccountMonthAmount] | list[MonthAmount]) -> dict[str, D]:
  return {cell["month"]: cell["amount"] for cell in cells}


class TestCopyActualsToMonths:
  def test_moves_each_month_to_the_same_calendar_month(self) -> None:
    cells = by_month(copy_actuals_to_months([actual("3010", "2026-03", -1000), actual("3010", "2026-11", -2500.5)], YEAR_2027))
    assert (cells["2027-03"], cells["2027-11"], cells["2027-01"]) == (-1000, D("-2500.5"), 0)

  def test_answers_every_month_for_each_account_so_a_second_copy_replaces_the_first(self) -> None:
    cells = copy_actuals_to_months([actual("5010", "2026-01", 12000), actual("3010", "2026-01", -50000)], YEAR_2027)
    assert [cell["account_number"] for cell in cells] == ["3010"] * 12 + ["5010"] * 12

  def test_scales_by_the_percentage_and_rounds_to_ore(self) -> None:
    # 333.33 * 1.05 = 349.9965
    assert by_month(copy_actuals_to_months([actual("6110", "2026-05", 333.33)], YEAR_2027, 5))["2027-05"] == 350
    assert by_month(copy_actuals_to_months([actual("3010", "2026-05", -1000)], YEAR_2027, -10))["2027-05"] == -900

  def test_maps_a_broken_year_and_an_18_month_source_gives_its_later_month(self) -> None:
    source = [actual("3010", "2025-01", -1), actual("3010", "2026-01", -2), actual("3010", "2026-06", -3)]
    for actuals in (source, source[::-1]):
      cells = by_month(copy_actuals_to_months(actuals, fiscal_year_months("2027-07-01", "2028-06-30")))
      assert (cells["2028-01"], cells["2028-06"], cells["2027-07"]) == (-2, -3, 0)

  def test_leaves_arets_resultat_out(self) -> None:
    cells = copy_actuals_to_months([actual("3010", "2026-12", -350000), actual("8999", "2026-12", 350000)], YEAR_2027)
    assert {cell["account_number"] for cell in cells} == {"3010"}

  def test_copies_nothing_without_actuals(self) -> None:
    assert copy_actuals_to_months([], YEAR_2027, 10) == []

  def test_keeps_account_numbers_as_strings(self) -> None:
    assert isinstance(copy_actuals_to_months([actual("3010", "2026-01", -1)], YEAR_2027)[0]["account_number"], str)


class TestSpreadEvenly:
  def test_the_same_ore_amount_and_the_remainder_last(self) -> None:
    months = spread_evenly(D(100), YEAR_2027)
    assert [m["amount"] for m in months] == [D("8.33")] * 11 + [D("8.37")]
    assert [m["month"] for m in months] == YEAR_2027

  @pytest.mark.parametrize("total", ["-1200000", "-1000000.01", "0.05", "999999.99", "-7"])
  def test_adds_up_exactly(self, total: str) -> None:
    amounts = [m["amount"] for m in spread_evenly(D(total), YEAR_2027)]
    assert sum(amounts) == D(total)
    assert all(amount == amount.quantize(D("0.01")) for amount in amounts)

  def test_spreads_over_the_months_the_year_holds(self) -> None:
    short = spread_evenly(D(700), fiscal_year_months("2026-06-15", "2026-12-31"))
    assert by_month(short) == {f"2026-{month:02d}": 100 for month in range(6, 13)}
    assert len(spread_evenly(D(1800), fiscal_year_months("2026-07-01", "2027-12-31"))) == 18

  def test_answers_no_months_for_no_months(self) -> None:
    assert spread_evenly(D(100), []) == []


class TestSpreadByProfile:
  def test_follows_last_years_season(self) -> None:
    months, fell_back = spread_by_profile(D(-1000), YEAR_2027, profile(m2026_06=-300, m2026_07=-600, m2026_08=-100))
    assert not fell_back
    assert {month: amount for month, amount in by_month(months).items() if amount} == {"2027-06": -300, "2027-07": -600, "2027-08": -100}
    assert not any(m["amount"].is_signed() for m in months if not m["amount"])

  def test_puts_the_ore_remainder_last(self) -> None:
    months, _ = spread_by_profile(D(100), YEAR_2027, {f"{month:02d}": D(1) for month in range(1, 13)})
    assert [m["amount"] for m in months] == [D("8.33")] * 11 + [D("8.37")]

  def test_falls_back_to_even_when_last_year_sums_to_zero(self) -> None:
    months, fell_back = spread_by_profile(D(1200), YEAR_2027, profile(m2026_03=500, m2026_04=-500))
    assert fell_back
    assert [m["amount"] for m in months] == [100] * 12

  def test_a_month_booked_against_the_year_gets_no_share(self) -> None:
    # A credit note month: weights by r / sum would make January 500 times the yearly amount.
    months, fell_back = spread_by_profile(D(12000), YEAR_2027, profile(m2026_01=5000, m2026_02=-4990))
    assert not fell_back
    assert [m["amount"] for m in months] == [12000] + [0] * 11

  def test_falls_back_to_even_without_history(self) -> None:
    months, fell_back = spread_by_profile(D(1200), YEAR_2027, {})
    assert fell_back
    assert sum(m["amount"] for m in months) == 1200

  def test_normalises_over_the_budget_years_own_months(self) -> None:
    # An 18-month source year holds January twice; the later one wins.
    season = profile(m2025_01=999, m2026_01=100, m2026_02=100)
    assert season["01"] == 100
    months, _ = spread_by_profile(D(1000), YEAR_2027, season)
    assert by_month(months)["2027-01"] == 500
    assert sum(m["amount"] for m in months) == 1000
