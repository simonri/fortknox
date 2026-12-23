"""Port of src/lib/bookkeeping/__tests__/gross-split.test.ts (31 cases). The sweeps over every öre compare in plain code
and assert once."""

import math
from collections.abc import Callable

import pytest
from api.bookkeeping.gross_split import (
  HIGHEST_VAT_RATE,
  gross_vat,
  max_vat_in_gross,
  net_vat,
  rate_of_stated_vat,
  split_gross_vat,
  stated_vat_fits_rate,
  treatment_for_rate,
  vat_within_gross_ceiling,
)
from api.money import js_math_round, round_ore_double

RATES = (0.25, 0.12, 0.06)


def is_plus_zero(value: float) -> bool:
  return value == 0 and math.copysign(1, value) == 1


class TestNetVat:
  def test_is_the_net_times_the_rate(self) -> None:
    assert [net_vat(100, rate) for rate in RATES] == [25, 12, 6]
    assert net_vat(333.33, 0.25) == 83.33

  def test_rounds_an_exact_half_ore_up_whatever_the_binary_float_says(self) -> None:
    assert net_vat(0.58, 0.25) == 0.15  # 14,5 öre: Math.round(x * rate * 100) / 100 gave 0,14
    assert net_vat(2.75, 0.06) == 0.17  # 16,5 öre: roundOre(x * rate) gave 0,16
    assert net_vat(571.3, 0.25) == 142.83  # 142,825 kr

  def test_has_no_vat_at_a_rate_of_0_or_below_or_on_0_kr(self) -> None:
    assert net_vat(100, 0) == 0
    assert net_vat(100, -0.25) == 0
    assert net_vat(0, 0.25) == 0
    assert is_plus_zero(net_vat(-0.001, 0.25))

  def test_takes_the_net_to_the_ore_first(self) -> None:
    assert net_vat(100.004, 0.25) == 25
    assert net_vat(1.005, 0.25) == net_vat(1.01, 0.25)

  def test_rounds_a_negative_exact_half_toward_plus_infinity_as_round_ore_does(self) -> None:
    assert net_vat(-0.5, 0.25) == -0.12
    assert net_vat(-2.75, 0.06) == -0.16
    assert net_vat(-100, 0.25) == -25

  def test_takes_any_rate_in_basis_points_a_foreign_sellers_vat_too(self) -> None:
    assert net_vat(100, 0.19) == 19
    assert net_vat(100, 0.055) == 5.5

  def test_leaves_a_rate_finer_than_a_basis_point_as_stated(self) -> None:
    assert net_vat(10000, 0.09975) == 997.5
    assert net_vat(10000, 0.08875) == 887.5

  def test_agrees_with_whole_ore_times_basis_points_on_every_amount_both_signs(self) -> None:
    differ = [
      (ore, bp)
      for magnitude in range(1, 300001, 7)
      for ore in (magnitude, -magnitude)
      for bp in (2500, 1200, 600)
      if net_vat(ore / 100, bp / 10000) != ((ore * bp + 5000) // 10000) / 100
    ]
    assert differ == []


class TestStatedVatFitsRate:
  def test_takes_the_per_line_rounding_of_an_invoice(self) -> None:
    assert stated_vat_fits_rate(0.24, 0.99, 0.25) is True  # 0,25 on the subtotal
    assert stated_vat_fits_rate(250, 1000, 0.25) is True

  def test_takes_up_to_one_krona_either_way_not_more(self) -> None:
    assert [stated_vat_fits_rate(vat, 100, 0.25) for vat in (26, 24, 26.01, 23.99)] == [True, True, False, False]

  def test_refuses_several_rates_or_a_momsfri_part_under_one_rate(self) -> None:
    assert stated_vat_fits_rate(37, 200, 0.25) is False  # 100 at 25 % + 100 at 12 %
    assert stated_vat_fits_rate(25, 200, 0.25) is False  # half momsfri


class TestRateOfStatedVat:
  def test_reads_a_stated_vat_as_the_swedish_rate_it_is_of_the_net(self) -> None:
    assert rate_of_stated_vat(145, 580) == 0.25
    assert rate_of_stated_vat(77.68, 647.32) == 0.12
    assert rate_of_stated_vat(41.04, 683.96) == 0.06

  def test_reads_no_rate_for_a_mixed_invoice(self) -> None:
    assert rate_of_stated_vat(125, 600) is None

  def test_takes_the_nearer_of_two_rates_that_fit_a_small_amount(self) -> None:
    # 6 % of 4,72 kr is 0,28 kr; 25 % and 12 % are within a krona too.
    assert rate_of_stated_vat(0.28, 4.72) == 0.06
    assert rate_of_stated_vat(1.18, 4.72) == 0.25

  def test_reads_nothing_without_moms_or_without_a_net(self) -> None:
    assert rate_of_stated_vat(0, 100) is None
    assert rate_of_stated_vat(25, 0) is None
    assert rate_of_stated_vat(25, -100) is None


class TestNetVatParityWithTheCopiesItReplaced:
  """What the copies it replaced answered, per formula, with x = net x rate in floating point. The invoice line form,
  roundOre(net * percent / 100), never moves. The others move up one öre, only on exact halves."""

  @pytest.mark.parametrize("rate", RATES)
  def test_the_invoice_line_form_never_moves(self, rate: float) -> None:
    moved = [ore for ore in range(1, 300001) if round_ore_double((ore / 100 * (rate * 100)) / 100) != net_vat(ore / 100, rate)]
    assert moved == []

  @pytest.mark.parametrize(
    "old", [lambda net, rate: round_ore_double(net * rate), lambda net, rate: js_math_round(net * rate * 100) / 100], ids=["roundOre", "Math.round"]
  )
  def test_the_form_moves_one_ore_up_on_exact_halves_never_at_12_percent(self, old: Callable[[float, float], float]) -> None:
    moved = [
      ((ore * round(rate * 10000)) % 10000, rate, round((net_vat(ore / 100, rate) - old(ore / 100, rate)) * 100))
      for ore in range(1, 300001)
      for rate in RATES
      if net_vat(ore / 100, rate) != old(ore / 100, rate)
    ]
    assert moved
    assert {(remainder, up) for remainder, _, up in moved} == {(5000, 1)}
    assert 0.12 not in {rate for _, rate, _ in moved}


class TestSplitGrossVat:
  def test_splits_a_vat_inclusive_amount_into_vat_and_net(self) -> None:
    assert split_gross_vat(125, 0.25) == (25, 100)
    assert split_gross_vat(112, 0.12) == (12, 100)
    assert split_gross_vat(106, 0.06) == (6, 100)

  def test_rounds_an_exact_half_ore_up(self) -> None:
    assert split_gross_vat(0.42, 0.12) == (0.05, 0.37)
    assert split_gross_vat(0.7, 0.12) == (0.08, 0.62)

  def test_has_no_vat_at_a_rate_of_0_or_below_or_on_0_kr(self) -> None:
    assert split_gross_vat(100, 0) == (0, 100)
    assert split_gross_vat(100, -0.25) == (0, 100)
    assert split_gross_vat(0, 0.25) == (0, 0)

  def test_splits_a_refund_as_the_mirror_image_of_the_sale(self) -> None:
    for gross in (0.42, 0.7, 99.99, 1234.56):
      for rate in RATES:
        vat, net = split_gross_vat(gross, rate)
        assert split_gross_vat(-gross, rate) == (-vat, -net)

  def test_net_plus_vat_is_the_gross_to_the_ore(self) -> None:
    for ore in range(1, 20001, 7):
      for rate in RATES:
        vat, net = split_gross_vat(ore / 100, rate)
        assert round(vat * 100) + round(net * 100) == ore


class TestGrossVatParityWithTheCopiesItReplaced:
  """With x = gross x rate / (1 + rate) in floating point. The one difference allowed: at 12 % an exact half öre (gross is
  14 mod 28 öre), where the old formulas rounded the float below the half down, the split now takes 1 öre more VAT. 25 %
  and 6 % have no exact halves and must not move at all."""

  @pytest.mark.parametrize(
    "old",
    [lambda gross, rate: js_math_round(gross * rate / (1 + rate) * 100) / 100, lambda gross, rate: round_ore_double(gross * rate / (1 + rate))],
    ids=["Math.round", "roundOre"],
  )
  def test_identical_except_12_percent_exact_halves_plus_1_ore(self, old: Callable[[float, float], float]) -> None:
    moved = [
      (rate, g % 28, round((gross_vat(g / 100, rate) - old(g / 100, rate)) * 100))
      for g in range(1, 200001)
      for rate in RATES
      if gross_vat(g / 100, rate) != old(g / 100, rate)
    ]
    assert set(moved) <= {(0.12, 14, 1)}


class TestTreatmentForRate:
  def test_maps_the_three_swedish_rates_and_nothing_else(self) -> None:
    assert [treatment_for_rate(rate) for rate in (0.25, 0.12, 0.06, 0, 0.2)] == ["standard_25", "reduced_12", "reduced_6", None, None]


class TestVatWithinGrossCeiling:
  def test_the_ceiling_is_the_25_percent_share_of_the_gross_which_is_25_percent_of_the_net(self) -> None:
    assert HIGHEST_VAT_RATE == 0.25
    assert [max_vat_in_gross(gross) for gross in (125, -125, 1230.97, 0)] == [25, 25, 246.19, 0]

  def test_accepts_moms_at_the_exact_boundary_and_refuses_one_ore_above_it(self) -> None:
    assert vat_within_gross_ceiling(25, 125) is True
    assert vat_within_gross_ceiling(25.01, 125) is False
    assert vat_within_gross_ceiling(246.19, 1230.97) is True
    assert vat_within_gross_ceiling(246.2, 1230.97) is False

  def test_takes_the_sign_of_the_gross_away_an_expense_row_is_a_negative_amount(self) -> None:
    assert vat_within_gross_ceiling(25, -125) is True
    assert vat_within_gross_ceiling(25.01, -125) is False

  def test_compares_in_whole_ore_so_float_noise_on_the_boundary_does_not_refuse_it(self) -> None:
    assert vat_within_gross_ceiling(0.1 + 0.2, 1.5) is True  # 0,30000000000000004 on a ceiling of 0,30
    assert vat_within_gross_ceiling(round_ore_double(24.996), 125) is True
    assert vat_within_gross_ceiling(25.004, 125) is True
    assert vat_within_gross_ceiling(25.005, 125) is False

  def test_accepts_a_lower_or_mixed_rate_moms_and_refuses_a_misread(self) -> None:
    assert vat_within_gross_ceiling(12, 112) is True
    assert vat_within_gross_ceiling(18.5, 125) is True
    assert vat_within_gross_ceiling(125, 125) is False
    assert vat_within_gross_ceiling(1, 0) is False
