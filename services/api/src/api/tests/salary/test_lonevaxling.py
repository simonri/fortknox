"""Port of src/lib/salary/__tests__/lonevaxling.test.ts (8 cases): the löneväxling advisory calculator."""

from api.money import js_math_round
from api.salary.lonevaxling import calculate_lone_vaxling

CONFIG = {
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


def r(x: float) -> float:
  return js_math_round(x * 100) / 100


class TestCalculateLoneVaxling:
  def test_applies_1_058_factor_to_pension_contribution(self) -> None:
    assert calculate_lone_vaxling(5000, 60000, CONFIG).pension_contribution == r(5000 * 1.058)

  def test_reduces_salary_by_exact_reduction_amount(self) -> None:
    assert calculate_lone_vaxling(5000, 60000, CONFIG).post_reduction_salary == 55000

  def test_calculates_saved_avgifter(self) -> None:
    assert calculate_lone_vaxling(5000, 60000, CONFIG).saved_avgifter == r(5000 * 0.3142)

  def test_calculates_slp_on_pension_at_24_26_percent(self) -> None:
    assert calculate_lone_vaxling(5000, 60000, CONFIG).slp_on_pension == r(5000 * 1.058 * 0.2426)

  def test_warns_when_post_reduction_salary_drops_below_pgi_floor(self) -> None:
    # PGI floor = 8.07 × 83400 / 12 = 56 086.50 (Node); post-reduction 40 000 is below it.
    result = calculate_lone_vaxling(20000, 60000, CONFIG)
    assert len(result.warnings) > 0
    assert "PGI-golv" in result.warnings[0]
    # The sentence as the TS template literal printed it (JS number text, not Python's 40000.0).
    assert result.warnings[0] == (
      "Varning: Ny lön 40000 SEK < PGI-golv 56086.5 SEK/mån. Reducerad allmän pension och sjukpenninggrundande inkomst (SGI)."
    )

  def test_does_not_warn_when_salary_stays_above_pgi_floor(self) -> None:
    result = calculate_lone_vaxling(3000, 80000, CONFIG)
    assert [w for w in result.warnings if "PGI" in w] == []

  def test_warns_when_annual_pension_exceeds_10_pbb_cap(self) -> None:
    # Cap = 10 × 59200 = 592 000 SEK/year; 50000 × 1.058 = 52 900 a month, 634 800 a year.
    result = calculate_lone_vaxling(50000, 100000, CONFIG)
    assert any("PBB" in w for w in result.warnings)
    assert "Varning: Årsvis pensionsavsättning 634800 SEK överstiger taket 592000 SEK (10 × PBB)." in result.warnings

  def test_returns_calculation_steps_for_transparency(self) -> None:
    result = calculate_lone_vaxling(5000, 60000, CONFIG)
    assert len(result.steps) >= 5
    assert any(s.label == "Pensionsavsättning" for s in result.steps)
    assert any(s.label == "Särskild löneskatt på pension" for s in result.steps)
