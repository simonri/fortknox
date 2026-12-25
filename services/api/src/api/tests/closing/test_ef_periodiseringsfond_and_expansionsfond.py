"""Port of src/lib/bokslut/__tests__/ef-periodiseringsfond-and-expansionsfond.test.ts (25 cases)."""

from decimal import Decimal
from typing import Any

import pytest
from api.closing.enskild_firma.expansionsfond import ExpansionsfondResult, calculate_expansionsfond_change
from api.closing.enskild_firma.periodiseringsfond import classify_ef_pfonder, propose_ef_pfond_ateforing, propose_ef_pfond_avsattning
from api.closing.enskild_firma.types import EfDeclarationItem


def fond(cohort_year: int, balance: Decimal | int) -> dict[str, Any]:
  return {"cohort_year": cohort_year, "balance": balance}


class TestAvsattning:
  def test_caps_at_30_percent_of_surplus(self) -> None:
    proposal = propose_ef_pfond_avsattning(surplus=100_000, fiscal_year=2026, desired_amount=50_000)
    assert proposal is not None
    assert proposal["amount"] == 30_000
    assert "30" in proposal["warnings"][0]

  def test_returns_none_on_zero_or_negative_surplus(self) -> None:
    assert propose_ef_pfond_avsattning(surplus=0, fiscal_year=2026) is None
    assert propose_ef_pfond_avsattning(surplus=-1, fiscal_year=2026) is None


class TestAteforing:
  def test_forces_full_reversal_of_6_year_old_fonder(self) -> None:
    (item,) = propose_ef_pfond_ateforing([fond(2020, 50_000)], 2026)
    assert item["amount"] == 50_000
    assert "6-årsgränsen" in item["warnings"][0]

  def test_caps_a_voluntary_ateforing_to_the_balance(self) -> None:
    (item,) = propose_ef_pfond_ateforing([fond(2023, 20_000)], 2026, voluntary_amount=100_000)
    assert (item["amount"], item["warnings"]) == (20_000, [])

  def test_returns_a_fund_in_its_sixth_year_in_full_and_nothing_younger_unasked(self) -> None:
    # swedish-ef-skatteplanering, periodiseringsfond-expansionsfond-ef.md (Återföring): at the latest in the sixth year after
    # the avsättning, earlier återföring is voluntary.
    (item,) = propose_ef_pfond_ateforing([fond(2019, 40_000), fond(2021, 25_000)], 2025)
    computation = item["computation"]
    assert (computation["cohort_year"], computation["latest_return_year"], computation["was_mandatory"]) == (2019, 2025, True)
    assert item["amount"] == 40_000

  def test_needs_no_ateforing_for_a_fund_not_yet_due(self) -> None:
    assert propose_ef_pfond_ateforing([fond(2023, 20_000)], 2026) == []

  def test_has_nothing_to_return_without_funds(self) -> None:
    assert propose_ef_pfond_ateforing([], 2026) == []

  def test_takes_a_voluntary_ateforing_from_the_oldest_fund_first(self) -> None:
    items = propose_ef_pfond_ateforing([fond(2023, 20_000), fond(2022, 10_000)], 2026, voluntary_amount=15_000)
    assert [(item["computation"]["cohort_year"], item["amount"]) for item in items] == [(2022, 10_000), (2023, 5_000)]

  def test_returns_a_fund_past_its_last_year_and_says_to_check_the_earlier_declaration(self) -> None:
    (item,) = propose_ef_pfond_ateforing([fond(2018, 12_000)], 2026)
    assert item["amount"] == 12_000
    assert "senast i 2024 års deklaration" in item["warnings"][0]


class TestFundStates:
  def test_orders_funds_oldest_first_and_marks_each_against_the_closing_year(self) -> None:
    states = classify_ef_pfonder([fond(2022, 5_000), fond(2018, 1_000), fond(2019, 2_000), fond(2025, 3_000), fond(2021, 0)], 2025)
    assert [(state["cohort_year"], state["status"], state["latest_return_year"]) for state in states] == [
      (2018, "overdue", 2024),
      (2019, "mandatory", 2025),
      (2022, "optional", 2028),
      (2025, "invalid", 2031),
    ]

  def test_sums_a_repeated_avsattningsar_into_one_fund(self) -> None:
    states = classify_ef_pfonder([fond(2022, Decimal("1000.1")), fond(2022, Decimal("2000.2"))], 2025)
    assert states == [{"cohort_year": 2022, "balance": Decimal("3000.3"), "latest_return_year": 2028, "status": "optional"}]


LARGE_R35 = 10_000_000
"""Expansionsfond (IL 34 kap; NE R35-R37). Skatteverket, Expansionsfond: the ökning is "högst inkomsten i näringsverksamheten före
avsättning till expansionsfond", the sum in R35, and the whole fund at most 125,94 % of the kapitalunderlag at year-end; a fund
above that "måste" return the excess. A generous R35 isolates the 125,94 % cap."""


def change(r35: int = LARGE_R35, **amounts: int) -> ExpansionsfondResult:
  return calculate_expansionsfond_change(result_before_expansionsfond=r35, **amounts)


def item_of(result: ExpansionsfondResult) -> EfDeclarationItem:
  assert result.item is not None
  return result.item


class TestExpansionsfond:
  def test_caps_avsattning_at_125_94_percent_of_kapitalunderlag(self) -> None:
    # Skatteverket: Johan, 100 000 gives 125 940.
    result = change(kapitalunderlag=100_000, existing_balance=0, desired_change=200_000)
    assert (item_of(result)["amount"], result.r36) == (125_940, 125_940)
    assert "125,94" in item_of(result)["warnings"][0]

  def test_caps_the_okning_at_r35_the_result_before_it_as_well(self) -> None:
    # An underskott made by the avsättning is what the form forbids ("dock högst överskott vid R35").
    result = change(120_000, kapitalunderlag=400_000, desired_change=300_000)
    item = item_of(result)
    assert result.r36 == 120_000
    assert (item["kind"], item["amount"], item["ne_ruta"]) == ("expansionsfond_avsattning", 120_000, "R36")
    assert "R35" in item["warnings"][0]

  def test_allows_no_okning_on_a_loss(self) -> None:
    assert change(-10_000, kapitalunderlag=400_000, desired_change=50_000).r36 == 0

  def test_limits_ateforing_to_existing_balance(self) -> None:
    result = change(kapitalunderlag=100_000, existing_balance=30_000, desired_change=-50_000)
    assert (item_of(result)["kind"], item_of(result)["amount"], result.r37) == ("expansionsfond_ateforing", 30_000, 30_000)

  def test_allows_a_minskning_in_a_loss_year(self) -> None:
    # Skatteverket: Edin.
    result = change(-100_000, kapitalunderlag=500_000, existing_balance=200_000, desired_change=-100_000)
    assert (result.r36, result.r37, result.new_balance) == (0, 100_000, 100_000)

  def test_returns_the_part_of_the_fund_above_the_cap_even_when_nothing_was_asked(self) -> None:
    # 125,94 % of 100 000 = 125 940; a fund of 200 000 must give back 74 060.
    result = change(kapitalunderlag=100_000, existing_balance=200_000)
    item = item_of(result)
    assert (result.r36, result.r37, result.new_balance) == (0, 74_060, 125_940)
    assert (item["kind"], item["ne_ruta"], item["amount"]) == ("expansionsfond_ateforing", "R37", 74_060)
    assert "måste återföras" in item["warnings"][0]

  def test_turns_an_asked_okning_into_the_forced_minskning_when_the_fund_is_above_the_cap(self) -> None:
    result = change(kapitalunderlag=100_000, existing_balance=200_000, desired_change=10_000)
    assert (result.r36, result.r37) == (0, 74_060)

  def test_keeps_an_asked_minskning_larger_than_the_forced_one(self) -> None:
    assert change(kapitalunderlag=100_000, existing_balance=200_000, desired_change=-150_000).r37 == 150_000

  def test_returns_the_whole_fund_when_the_kapitalunderlag_is_negative(self) -> None:
    result = change(kapitalunderlag=-20_000, existing_balance=50_000)
    assert (result.r37, result.new_balance) == (50_000, 0)

  def test_forces_nothing_while_the_kapitalunderlag_is_not_entered(self) -> None:
    assert change(existing_balance=200_000) == ExpansionsfondResult(r36=0, r37=0, new_balance=200_000, item=None)

  def test_returns_no_item_when_the_desired_change_is_0_and_the_fund_fits(self) -> None:
    assert change(kapitalunderlag=100_000, desired_change=0).item is None


class TestRutor:
  """Rutor per Skatteverket's NE-bilaga (SKV 2161): R32 återföring and R34 avsättning periodiseringsfond, R36 ökning and R37
  minskning expansionsfond."""

  def test_periodiseringsfond_avsattning_in_r34_ateforing_in_r32(self) -> None:
    avsattning = propose_ef_pfond_avsattning(surplus=100_000, fiscal_year=2026)
    assert avsattning is not None
    (ateforing,) = propose_ef_pfond_ateforing([fond(2020, 50_000)], 2026)
    for item, ruta in ((avsattning, "R34"), (ateforing, "R32")):
      assert item["ne_ruta"] == ruta
      assert ruta in item["description"]

  @pytest.mark.parametrize(("desired", "ruta", "punkt"), [(10_000, "R36", "punkt 12.1"), (-10_000, "R37", "punkt 12.2")])
  def test_expansionsfond_okning_in_r36_minskning_in_r37(self, desired: int, ruta: str, punkt: str) -> None:
    item = item_of(change(kapitalunderlag=100_000, existing_balance=30_000 if desired < 0 else 0, desired_change=desired))
    assert item["ne_ruta"] == ruta
    assert punkt in item["description"]

  def test_an_avsattning_capped_to_0_is_still_an_avsattning_not_an_ateforing(self) -> None:
    item = item_of(change(kapitalunderlag=0, desired_change=10_000))
    assert (item["kind"], item["ne_ruta"], item["amount"]) == ("expansionsfond_avsattning", "R36", 0)
    assert "125,94" in item["warnings"][0]
