"""Port of src/lib/bokslut/__tests__/rounding.test.ts (6 cases): lib/bokslut/rounding.ts re-exports lib/money's roundOre and
ORE_TOLERANCE, so its module here is api.money."""

from decimal import Decimal

import pytest
from api.money import ORE_TOLERANCE, round_ore

D = Decimal


def test_rounds_typical_positive_amounts_to_two_decimals() -> None:
  assert [round_ore(D(x)) for x in ("1.234", "1.235", "1.236")] == [D("1.23"), D("1.24"), D("1.24")]


def test_rounds_negative_amounts() -> None:
  assert [round_ore(D(x)) for x in ("-1.234", "-1.236")] == [D("-1.23"), D("-1.24")]


def test_returns_0_unchanged() -> None:
  assert round_ore(0) == 0
  assert abs(round_ore(-0.0)) == 0


def test_exposes_a_half_ore_tolerance_constant() -> None:
  assert D("0.005") == ORE_TOLERANCE


@pytest.mark.parametrize(
  "parts",
  [
    "100 200 300",
    "1.11 2.22 3.33",
    "1.005 2.005 3.005",
    "-100 50 50",
    "-1.234 2.345 -3.456",
    "0.1 0.2 0.3",
    "12345.67 -12345.67",
    "1000000.01 2000000.02 3000000.03",
  ],
)
def test_the_sum_of_rounded_parts_drifts_at_most_half_an_ore_per_part(parts: str) -> None:
  amounts = [D(part) for part in parts.split()]
  summed_then_rounded = round_ore(sum(amounts, D(0)))
  rounded_then_summed = round_ore(sum((round_ore(amount) for amount in amounts), D(0)))
  assert abs(summed_then_rounded - rounded_then_summed) <= ORE_TOLERANCE * len(amounts)


def test_is_idempotent() -> None:
  for sample in (D("1.005"), D("-2.345"), D("99.999"), D("-0.005")):
    assert round_ore(round_ore(sample)) == round_ore(sample)
