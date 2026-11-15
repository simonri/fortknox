"""Accounted's src/lib/__tests__/money.test.ts against api.money (same scenarios, same expected values).

The TS helpers return doubles; the port returns the Decimal of that double (`from_double`), and `round_ore_double`
is the double-returning form, used here wherever the TS asserted with Object.is (the sign of zero, NaN).
"""

import math
from decimal import Decimal

import pytest
from api.money import (
  ORE_ROUNDING_ACCOUNT,
  ORE_TOLERANCE,
  equal_ore,
  is_zero_ore,
  round_ore,
  round_ore_double,
  sum_ore,
  truncate_to_whole_kronor,
)


def is_negative_zero(value: Decimal) -> bool:
  return value == 0 and value.is_signed()


class TestRoundOre:
  def test_rounds_exact_half_ore_values_up_where_naive_math_round_fails(self) -> None:
    assert round_ore(1.005) == Decimal("1.01")
    assert round_ore(2.675) == Decimal("2.68")
    assert round_ore(0.615) == Decimal("0.62")

  def test_rounds_exact_halves_up_at_every_magnitude_not_only_near_1(self) -> None:
    assert round_ore(2.135) == Decimal("2.14")
    assert round_ore(8.575) == Decimal("8.58")
    assert round_ore(10.075) == Decimal("10.08")
    assert round_ore(1005.005) == Decimal("1005.01")
    assert round_ore(12345.675) == Decimal("12345.68")

  def test_leaves_well_formed_decimals_untouched(self) -> None:
    assert round_ore(1.234) == Decimal("1.23")
    assert round_ore(1.235) == Decimal("1.24")
    assert round_ore(100) == Decimal("100")
    assert round_ore(1234.56) == Decimal("1234.56")

  def test_leaves_well_formed_decimals_untouched_at_large_magnitude_too(self) -> None:
    assert round_ore(98765.43) == Decimal("98765.43")
    assert round_ore(1234567.89) == Decimal("1234567.89")
    assert round_ore(99999999.99) == Decimal("99999999.99")
    assert round_ore(12345.671) == Decimal("12345.67")
    assert round_ore(12345.679) == Decimal("12345.68")

  def test_collapses_accumulated_float_drift(self) -> None:
    assert round_ore(0.1 + 0.2) == Decimal("0.3")
    assert round_ore(16073.999999999998) == Decimal("16074")

  def test_preserves_the_sign_of_negative_zero(self) -> None:
    assert math.copysign(1, round_ore_double(-0.0)) == -1
    assert is_negative_zero(round_ore(-0.0))
    assert round_ore(0) == 0

  def test_collapses_a_sub_ore_negative_to_a_plain_zero_never_negative_zero(self) -> None:
    assert math.copysign(1, round_ore_double(-0.001)) == 1
    assert not is_negative_zero(round_ore(-0.001))
    assert round_ore(-0.001) == 0
    assert round_ore(-0.004) == 0
    assert round_ore(-0.006) == Decimal("-0.01")

  def test_passes_non_finite_values_through_untouched(self) -> None:
    assert math.isnan(round_ore_double(math.nan))
    assert round_ore(math.nan).is_nan()
    assert round_ore_double(math.inf) == math.inf
    assert round_ore_double(-math.inf) == -math.inf
    assert round_ore(math.inf) == Decimal("Infinity")
    assert round_ore(-math.inf) == Decimal("-Infinity")

  def test_handles_negative_amounts(self) -> None:
    assert round_ore(-1.234) == Decimal("-1.23")
    assert round_ore(-99.999) == Decimal("-100")
    # Negative exact halves round toward +Infinity (Math.round's asymmetry, a founder decision).
    assert round_ore(-1.005) == Decimal("-1")
    assert round_ore(-10.075) == Decimal("-10.07")
    assert round_ore(-12345.675) == Decimal("-12345.67")

  def test_rounds_every_positive_exact_half_up_across_a_full_sweep_of_magnitudes(self) -> None:
    failures: list[str] = []
    for thousandths in range(5, 200_000, 10):
      literal = f"{thousandths // 1000}.{thousandths % 1000:03d}"
      expected = float(f"{(thousandths + 5) // 10}e-2")
      actual = round_ore_double(float(literal))
      if actual != expected or math.copysign(1, actual) != math.copysign(1, expected):
        failures.append(f"{literal} -> {actual}, expected {expected}")
    assert failures == []


class TestTruncateToWholeKronor:
  def test_drops_the_ore_entirely_truncation_never_rounding(self) -> None:
    assert truncate_to_whole_kronor(16073.84) == Decimal("16073")
    assert truncate_to_whole_kronor(16073.99) == Decimal("16073")
    assert truncate_to_whole_kronor(16073.5) == Decimal("16073")
    assert truncate_to_whole_kronor(0.84) == 0

  def test_leaves_whole_krona_amounts_untouched(self) -> None:
    assert truncate_to_whole_kronor(16073) == Decimal("16073")
    assert truncate_to_whole_kronor(0) == 0

  def test_does_not_lose_a_krona_to_ieee_drift_just_below_an_integer(self) -> None:
    assert truncate_to_whole_kronor(16073.999999999998) == Decimal("16074")
    assert truncate_to_whole_kronor(6.999999999999999) == Decimal("7")

  def test_truncates_negative_amounts_toward_zero_and_normalizes_negative_zero(self) -> None:
    assert truncate_to_whole_kronor(-5.99) == Decimal("-5")
    assert truncate_to_whole_kronor(-0.84) == 0
    assert not is_negative_zero(truncate_to_whole_kronor(-0.84))


class TestOreTolerance:
  def test_is_half_an_ore(self) -> None:
    assert ORE_TOLERANCE == Decimal("0.005")

  def test_treats_sub_ore_float_drift_as_equal(self) -> None:
    assert equal_ore(0.1 + 0.2, 0.3) is True
    assert equal_ore(100.001, 100.0) is True

  def test_flags_a_real_one_ore_discrepancy_as_not_equal(self) -> None:
    assert equal_ore(100.01, 100.0) is False

  def test_is_zero_ore_absorbs_drift_around_zero(self) -> None:
    assert is_zero_ore(0.1 + 0.2 - 0.3) is True
    assert is_zero_ore(0.01) is False


class TestSumOre:
  def test_sums_then_rounds_once(self) -> None:
    assert sum_ore([0.1, 0.2]) == Decimal("0.3")
    assert sum_ore([1.005, 1.005]) == Decimal("2.01")
    assert sum_ore([]) == 0

  def test_rounds_a_large_total_half_up_like_round_ore_does(self) -> None:
    assert sum_ore([10000, 0.075]) == Decimal("10000.08")
    assert sum_ore([8.575]) == Decimal("8.58")


class TestLegacyBokslutRounding:
  @pytest.mark.needs_stub("api.closing.service.round_ore")
  def test_exposes_the_same_round_ore_and_ore_tolerance_from_the_legacy_path(self) -> None:
    from api.closing import service as legacy

    assert legacy.round_ore(1.005) == Decimal("1.01")
    assert legacy.round_ore(10.075) == Decimal("10.08")
    assert legacy.ORE_TOLERANCE == ORE_TOLERANCE  # type: ignore[attr-defined]


class TestOreRoundingAccount:
  @pytest.mark.needs_stub("api.accounts.service.get_bas_reference")
  def test_is_a_real_bas_2026_account_named_ores_och_kronutjamning(self) -> None:
    from api.accounts.service import get_bas_reference

    reference = get_bas_reference(ORE_ROUNDING_ACCOUNT)
    assert ORE_ROUNDING_ACCOUNT == "3740"
    assert reference is not None
    assert reference["account_name"] == "Öres- och kronutjämning"
    assert reference["account_class"] == 3

  def test_is_the_ts_constant(self) -> None:
    # The half of the case that needs no BAS catalogue.
    assert ORE_ROUNDING_ACCOUNT == "3740"
