"""Port of src/lib/salary/__tests__/benefits.test.ts (13 cases): bilförmån, kostförmån, friskvårdsbidrag and
cykelförmån. The whole input space is pinned by the parity fixtures (tests/parity/salary/calculate_*_benefit)."""

from typing import Any

from api.money import js_math_round
from api.salary.benefits import (
  BIKE_BENEFIT_TAX_FREE_ALLOWANCE,
  calculate_bike_benefit,
  calculate_car_benefit,
  calculate_wellness_benefit,
  get_meal_benefit_value,
)

CONFIG: dict[str, Any] = {
  "configYear": 2026,
  "avgifterTotal": 0.3142,
  "prisbasbelopp": 59200,
  "inkomstbasbelopp": 83400,
  "kostformanHeldag": 310,
  "kostformanLunch": 124,
  "kostformanFrukost": 62,
  "friskvardCap": 5000,
  "bilformanSlr": 0.0255,
}


def _car(**params: Any) -> dict[str, Any]:
  return calculate_car_benefit({"nybilspris": 350000, "fordonsskatt": 3600, "isEnvironmental": False, "highMileage": False, **params}, CONFIG)


class TestCalculateCarBenefit:
  def test_calculates_gen3_car_benefit(self) -> None:
    result = _car()
    # 0.29 x 59200 + 350000 x 0.02785 + 0.13 x 350000 + 3600 = 76015.5; / 12 = 6334.63.
    assert result["annualValue"] > 0
    assert result["monthlyValue"] == js_math_round(result["annualValue"] / 12 * 100) / 100
    assert len(result["steps"]) >= 2
    assert (result["annualValue"], result["monthlyValue"]) == (76015.5, 6334.63)

  def test_applies_environmental_reduction_for_electric_cars(self) -> None:
    standard = _car(nybilspris=500000)
    electric = _car(nybilspris=500000, fordonsskatt=360, isEnvironmental=True, environmentalType="electric")
    assert electric["annualValue"] < standard["annualValue"]

  def test_caps_environmental_reduction_at_half_the_price(self) -> None:
    result = _car(nybilspris=400000, isEnvironmental=True, environmentalType="electric")
    assert any("Miljöbils" in s["label"] for s in result["steps"])
    assert result["steps"][0]["input"] == {"nybilspris": 400000, "reduction": 200000}

  def test_applies_25_percent_high_mileage_reduction(self) -> None:
    normal = _car()
    high = _car(highMileage=True)
    assert high["annualValue"] == js_math_round(normal["annualValue"] * 0.75 * 100) / 100


class TestGetMealBenefitValue:
  def test_returns_the_2026_schablonvarde(self) -> None:
    assert get_meal_benefit_value("full_day", CONFIG) == 310
    assert get_meal_benefit_value("lunch", CONFIG) == 124
    assert get_meal_benefit_value("breakfast", CONFIG) == 62


class TestCalculateWellnessBenefit:
  def test_marks_as_tax_free_within_the_cap(self) -> None:
    result = calculate_wellness_benefit(3000, 0, CONFIG)
    assert result["taxable"] is False
    assert result["taxableAmount"] == 0

  def test_marks_the_entire_amount_taxable_when_the_cap_is_exceeded(self) -> None:
    result = calculate_wellness_benefit(3000, 3000, CONFIG)
    assert result["taxable"] is True
    assert result["taxableAmount"] == 6000
    assert result["steps"][0]["formula"] == "YTD 6000 > 5000: hela beloppet skattepliktigt"

  def test_handles_the_exact_cap_boundary(self) -> None:
    result = calculate_wellness_benefit(2500, 2500, CONFIG)
    assert result["taxable"] is False
    assert result["steps"][0]["formula"] == "YTD 5000 ≤ 5000: skattefritt"

  def test_handles_a_single_amount_exceeding_the_cap(self) -> None:
    result = calculate_wellness_benefit(6000, 0, CONFIG)
    assert result["taxable"] is True
    assert result["taxableAmount"] == 6000


class TestCalculateBikeBenefit:
  def test_is_tax_free_below_the_schablon(self) -> None:
    result = calculate_bike_benefit(2500)
    assert (result["annualTaxable"], result["monthlyValue"], result["taxFreePortion"]) == (0, 0, 2500)

  def test_taxes_only_the_excess_over_3000(self) -> None:
    result = calculate_bike_benefit(8400)
    assert (result["annualTaxable"], result["monthlyValue"], result["taxFreePortion"]) == (5400, 450, 3000)

  def test_handles_zero_or_negative_input(self) -> None:
    assert calculate_bike_benefit(0)["monthlyValue"] == 0
    assert calculate_bike_benefit(-100)["monthlyValue"] == 0

  def test_exposes_the_schablon_constant(self) -> None:
    assert BIKE_BENEFIT_TAX_FREE_ALLOWANCE == 3000
