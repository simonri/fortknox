"""Port of src/lib/salary/__tests__/traktamente.test.ts (10 cases): traktamente with the tremånadersregeln and meal
reductions, and milersättning per vehicle type."""

from typing import Any

from api.money import js_math_round
from api.salary.traktamente import calculate_mileage_allowance, calculate_traktamente

CONFIG: dict[str, Any] = {
  "configYear": 2026,
  "avgifterTotal": 0.3142,
  "avgifterAlderspension": 0.1021,
  "avgifterSjukforsakring": 0.0355,
  "avgifterForaldraforsakring": 0.0200,
  "avgifterEfterlevandepension": 0.0030,
  "avgifterArbetsmarknad": 0.0264,
  "avgifterArbetsskada": 0.0010,
  "avgifterAllmanLoneavgift": 0.1262,
  "avgifterReduced65plus": 0.1021,
  "avgifterYouthRate": 0.2081,
  "avgifterYouthSalaryCap": 25000,
  "avgifterVaxaStodRate": 0.1021,
  "avgifterVaxaStodCap": 35000,
  "avgifterMinimumAnnual": 1000,
  "egenavgifterTotal": 0.2897,
  "slpRate": 0.2426,
  "prisbasbelopp": 59200,
  "inkomstbasbelopp": 83400,
  "maxPgi": 625500,
  "sgiCeiling": 592000,
  "statligSkattBrytpunkt": 660400,
  "traktamenteHeldag": 300,
  "traktamenteHalvdag": 150,
  "traktamenteNatt": 150,
  "milersattningEgenBil": 25,
  "milersattningFormansbilFossil": 12,
  "milersattningFormansbilEl": 9.50,
  "kostformanHeldag": 310,
  "kostformanLunch": 124,
  "kostformanFrukost": 62,
  "friskvardCap": 5000,
  "bilformanSlr": 0.0255,
  "sjuklonRate": 0.80,
  "karensavdragFactor": 0.20,
  "maxKarensavdragPerYear": 10,
  "reducedAvgiftAge": 67,
}


def _r(x: float) -> float:
  return js_math_round(x * 100) / 100


def _trip(trip_type: str, days: float, meals: str = "none", months: float = 0) -> dict[str, Any]:
  return calculate_traktamente(trip_type=trip_type, days=days, meals_provided=meals, consecutive_months=months, config=CONFIG)  # type: ignore[arg-type]


class TestCalculateTraktamente:
  def test_calculates_full_day_traktamente_at_300_sek(self) -> None:
    result = _trip("full_day", 3)
    assert result["taxFree"] == 900
    assert result["taxable"] == 0

  def test_calculates_half_day_at_150_sek(self) -> None:
    assert _trip("half_day", 2)["taxFree"] == 300

  def test_applies_tremanadersregeln_70_percent_after_3_months(self) -> None:
    result = _trip("full_day", 1, months=4)
    assert result["taxFree"] == _r(300 * 0.70)
    # The employer pays the full rate (300): the excess is taxable.
    assert result["taxable"] == _r(300 - 210)

  def test_applies_tremanadersregeln_50_percent_after_2_years(self) -> None:
    result = _trip("full_day", 1, months=25)
    assert result["taxFree"] == 150
    assert result["taxable"] == 150

  def test_reduces_for_meals_provided_lunch_reduces_by_35_percent(self) -> None:
    meal_reduction = _r(300 * 0.35)
    assert _trip("full_day", 1, meals="lunch")["taxFree"] == _r(300 - meal_reduction)

  def test_reduces_for_all_meals_85_percent(self) -> None:
    meal_reduction = _r(300 * 0.85)
    assert _trip("full_day", 1, meals="all")["taxFree"] == _r(300 - meal_reduction)


class TestCalculateMileageAllowance:
  def test_calculates_own_car_at_25_sek_per_mil(self) -> None:
    result = calculate_mileage_allowance(mil=10, vehicle_type="own_car", paid_per_mil=25, config=CONFIG)
    assert result["taxFree"] == 250
    assert result["taxable"] == 0

  def test_calculates_company_car_fossil_at_12_sek_per_mil(self) -> None:
    result = calculate_mileage_allowance(mil=10, vehicle_type="company_car_fossil", paid_per_mil=12, config=CONFIG)
    assert result["taxFree"] == 120
    assert result["taxable"] == 0

  def test_calculates_company_car_electric_at_9_50_sek_per_mil(self) -> None:
    result = calculate_mileage_allowance(mil=10, vehicle_type="company_car_electric", paid_per_mil=9.50, config=CONFIG)
    assert result["taxFree"] == 95
    assert result["taxable"] == 0

  def test_marks_excess_as_taxable_when_paid_above_tax_free_rate(self) -> None:
    result = calculate_mileage_allowance(mil=10, vehicle_type="own_car", paid_per_mil=30, config=CONFIG)
    assert result["taxFree"] == 250
    assert result["taxable"] == 50
