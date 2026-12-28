"""Port of src/lib/bokslut/loss-carryforward/__tests__/calculator.test.ts: one year of the underskottsregister (IL 40 kap.)."""

from decimal import Decimal
from typing import Any

from api.closing.loss_carryforward_calculator import (
  AMOUNT_BLOCK_MULTIPLIER,
  AmountBlock,
  GroupBlock,
  LossYearInput,
  amount_block_limit,
  compute_loss_year,
  default_group_block_last_year,
)

D = Decimal
CHANGE_YEAR = GroupBlock("change_year")


def year(**stated: Any) -> dict[str, Any]:
  """The computed year's figures by name; plain numbers are amounts."""
  amounts = {name: D(str(value)) if isinstance(value, int | float) else value for name, value in stated.items()}
  computed = compute_loss_year(LossYearInput(**amounts))
  return {name: getattr(computed, name) for name in computed.__slots__}


def amount_block(acquisition_cost: int | None, capital_contributions: int = 0) -> AmountBlock:
  return AmountBlock(None if acquisition_cost is None else D(acquisition_cost), D(capital_contributions))


def continuing(pool: int | None) -> GroupBlock:
  return GroupBlock("continuing", None if pool is None else D(pool))


def assert_year(computed: dict[str, Any], **expected: Any) -> None:
  assert {name: computed[name] for name in expected} == expected


class TestNoBlock:
  """IL 40 kap. 2 §."""

  def test_carries_a_deficit_year_forward_in_full(self) -> None:
    assert_year(year(result_before_deficit=-120_000), deductible=0, taxable_result=-120_000, carried_forward=120_000, warnings=[])

  def test_deducts_the_whole_deficit_brought_forward_and_carries_what_the_result_cannot_absorb(self) -> None:
    assert_year(year(brought_forward=200_000, result_before_deficit=150_000), deductible=200_000, taxable_result=-50_000, carried_forward=50_000)

  def test_uses_up_a_deficit_smaller_than_the_overskott(self) -> None:
    assert_year(year(brought_forward=80_000, result_before_deficit=150_000), deductible=80_000, taxable_result=70_000, carried_forward=0)

  def test_adds_a_new_deficit_on_top_of_the_one_brought_forward(self) -> None:
    assert_year(year(brought_forward=80_000, result_before_deficit=-20_000), taxable_result=-100_000, carried_forward=100_000)

  def test_keeps_ore_exact(self) -> None:
    assert_year(year(brought_forward=1000.1, result_before_deficit=500.05), taxable_result=D("-500.05"), carried_forward=D("500.05"))

  def test_leaves_the_outcome_open_while_the_years_result_is_unknown_but_still_knows_the_deduction(self) -> None:
    assert_year(year(brought_forward=75_000), deductible=75_000, taxable_result=None, carried_forward=None, warnings=[])


class TestAmountBlock:
  """IL 40 kap. 15-16 §§."""

  def test_is_300_percent_of_the_utgift(self) -> None:
    assert AMOUNT_BLOCK_MULTIPLIER == 3
    assert amount_block_limit(D(100_000), D(0)) == 300_000

  def test_reduces_the_utgift_by_kapitaltillskott_never_below_zero(self) -> None:
    assert amount_block_limit(D(250_000), D(50_000)) == 600_000
    assert amount_block_limit(D(100_000), D(150_000)) == 0

  def test_cuts_the_deficit_above_300_percent_of_the_utgift_less_tillskott_for_good(self) -> None:
    # Deficit 1 000 000 brought into the year of the change; utgift 250 000, tillskott 50 000 the year before: limit
    # 3 x 200 000 = 600 000.
    assert_year(
      year(brought_forward=1_000_000, result_before_deficit=100_000, amount_block=amount_block(250_000, 50_000)),
      amount_block_limit=600_000,
      computed_amount_block_reduction=400_000,
      amount_block_reduction=400_000,
      deductible=600_000,
      taxable_result=-500_000,
      carried_forward=500_000,
    )

  def test_cuts_nothing_when_the_deficit_is_within_the_limit(self) -> None:
    computed = year(brought_forward=300_000, result_before_deficit=0, amount_block=amount_block(200_000))
    assert_year(computed, amount_block_reduction=0, carried_forward=300_000)

  def test_cuts_the_whole_deficit_when_tillskott_exceed_the_utgift(self) -> None:
    computed = year(brought_forward=400_000, result_before_deficit=50_000, amount_block=amount_block(100_000, 150_000))
    assert_year(computed, amount_block_reduction=400_000, deductible=0, taxable_result=50_000, carried_forward=0)

  def test_warns_and_cuts_nothing_while_the_utgift_is_missing(self) -> None:
    computed = year(brought_forward=400_000, result_before_deficit=0, amount_block=amount_block(None))
    assert_year(computed, amount_block_reduction=0, computed_amount_block_reduction=None, warnings=["amount_block_missing_cost"])

  def test_takes_a_manual_4_14_b_and_says_when_it_differs_from_the_computed_one(self) -> None:
    """40:17 a, ackord, konkurs."""
    lost_all = year(brought_forward=200_000, result_before_deficit=50_000, manual_amount_block_reduction=200_000)
    assert_year(lost_all, amount_block_reduction=200_000, taxable_result=50_000, carried_forward=0, warnings=[])
    differs = year(brought_forward=1_000_000, result_before_deficit=0, amount_block=amount_block(250_000), manual_amount_block_reduction=100_000)
    assert_year(differs, amount_block_reduction=100_000, computed_amount_block_reduction=250_000, warnings=["amount_block_manual_differs"])

  def test_never_cuts_more_than_was_brought_forward(self) -> None:
    assert_year(year(brought_forward=10_000, result_before_deficit=0, manual_amount_block_reduction=50_000), amount_block_reduction=10_000)


class TestGroupBlock:
  """IL 40 kap. 18 §."""

  def test_lasts_through_the_fifth_beskattningsar_after_the_year_it_entered(self) -> None:
    assert default_group_block_last_year(2026) == 2031

  def test_caps_the_old_deficit_at_the_overskott_without_koncernbidrag_in_the_year_of_the_change(self) -> None:
    # Result 400 000 of which 300 000 is koncernbidrag received: only 100 000 of the old deficit is deducted, 400 000 waits
    # (4.14 c).
    assert_year(
      year(brought_forward=500_000, result_before_deficit=400_000, group_contributions_received=300_000, group_block=CHANGE_YEAR),
      computed_group_block_reduction=400_000,
      group_block_reduction=400_000,
      deductible=100_000,
      taxable_result=300_000,
      carried_forward=400_000,
    )

  def test_applies_the_cap_to_what_the_beloppssparr_leaves(self) -> None:
    assert_year(
      year(
        brought_forward=1_000_000,
        result_before_deficit=250_000,
        group_contributions_received=200_000,
        amount_block=amount_block(100_000),
        group_block=CHANGE_YEAR,
      ),
      amount_block_reduction=700_000,
      group_block_reduction=250_000,
      deductible=50_000,
      taxable_result=200_000,
      carried_forward=250_000,
    )

  def test_keeps_the_whole_pool_on_4_14_c_in_a_loss_year_and_carries_it_with_the_new_deficit(self) -> None:
    computed = year(brought_forward=400_000, result_before_deficit=-50_000, group_block=continuing(400_000))
    assert_year(computed, group_block_reduction=400_000, deductible=0, taxable_result=-50_000, carried_forward=450_000)

  def test_lets_the_pool_go_once_the_overskott_without_koncernbidrag_covers_it(self) -> None:
    """New deficits are never spärrade."""
    computed = year(brought_forward=450_000, result_before_deficit=600_000, group_contributions_received=100_000, group_block=continuing(400_000))
    assert_year(computed, group_block_reduction=0, deductible=450_000, taxable_result=150_000, carried_forward=0)

  def test_warns_instead_of_guessing_when_the_years_result_or_the_previous_year_is_missing(self) -> None:
    no_result = year(brought_forward=100_000, group_block=CHANGE_YEAR)
    assert_year(no_result, group_block_reduction=0, warnings=["group_block_missing_result"])
    no_pool = year(brought_forward=100_000, result_before_deficit=10_000, group_block=continuing(None))
    assert_year(no_pool, group_block_reduction=0, warnings=["group_block_missing_pool"])

  def test_takes_a_manual_4_14_c_and_says_when_it_differs(self) -> None:
    computed = year(
      brought_forward=500_000,
      result_before_deficit=400_000,
      group_contributions_received=300_000,
      group_block=CHANGE_YEAR,
      manual_group_block_reduction=350_000,
    )
    assert_year(computed, group_block_reduction=350_000, warnings=["group_block_manual_differs"], carried_forward=350_000)
