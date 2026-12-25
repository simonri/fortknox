"""Port of src/lib/salary/__tests__/lonevaxling.test.ts (2 cases): the pension provision of a löneväxling."""

from api.money import js_math_round
from api.salary.lonevaxling import calculate_lone_vaxling_pension_provision

SLP_RATE = 0.2426


def r(x: float) -> float:
  return js_math_round(x * 100) / 100


class TestCalculateLoneVaxlingPensionProvision:
  def test_applies_1_058_factor_to_pension_contribution(self) -> None:
    assert calculate_lone_vaxling_pension_provision(5000, SLP_RATE).pension_contribution == r(5000 * 1.058)

  def test_calculates_slp_on_pension_at_24_26_percent(self) -> None:
    assert calculate_lone_vaxling_pension_provision(5000, SLP_RATE).slp_on_pension == r(5000 * 1.058 * 0.2426)
