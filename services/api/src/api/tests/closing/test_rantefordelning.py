"""Port of src/lib/bokslut/__tests__/rantefordelning-calculator.test.ts (18 cases). Worked examples are Skatteverket's
(Räntefördelning, inkomstår 2025: positive 7,96 %, negative 2,96 %) and the swedish-ef-skatteplanering skill's
(rantefordelning-planning.md: SLR 1,96 % for 2025, 2,55 % for 2026, 2,62 % for 2024)."""

import re
from decimal import Decimal
from typing import Any

import pytest
from api.closing.enskild_firma.rantefordelning import NEGATIVE_THRESHOLD, RantefordelningResult, beskattningsar_months, calculate_rantefordelning


def year(value: int) -> dict[str, Any]:
  return {"period_start": f"{value}-01-01", "period_end": f"{value}-12-31"}


NINE_MONTHS = {"period_start": "2025-04-01", "period_end": "2025-12-31"}


def rf(kapitalunderlag: int, **overrides: Any) -> RantefordelningResult:
  return calculate_rantefordelning(**{"kapitalunderlag": kapitalunderlag, "result_before_rantefordelning": 10_000_000, **year(2025), **overrides})


class TestTheRateFollowsTheInkomstar:
  def test_uses_7_96_percent_for_inkomstar_2025(self) -> None:
    # Skatteverket: Dilba, 1 000 000 kr gives 79 600 kr.
    result = rf(1_000_000, result_before_rantefordelning=300_000)
    (item,) = result.items
    assert result.r30 == 79_600
    assert (item["kind"], item["amount"], item["ne_ruta"]) == ("rantefordelning_positive", 79_600, "R30")
    assert (item["computation"]["incomeYear"], item["computation"]["positiveRatePct"]) == (2025, Decimal("7.96"))

  def test_uses_8_55_percent_for_inkomstar_2026(self) -> None:
    assert rf(1_000_000, **year(2026)).r30 == 85_500

  def test_uses_2_96_percent_for_negativ_rantefordelning_2025(self) -> None:
    # Skatteverket: Emma, -1 000 000 kr gives 29 600 kr.
    result = rf(-1_000_000, result_before_rantefordelning=300_000)
    (item,) = result.items
    assert (result.r31, result.r30) == (29_600, 0)
    assert (item["kind"], item["amount"], item["ne_ruta"]) == ("rantefordelning_negative", 29_600, "R31")
    assert "-500 000" in item["warnings"][0]

  def test_uses_3_55_percent_for_negativ_rantefordelning_2026(self) -> None:
    assert rf(-600_000, **year(2026)).r31 == 21_300

  def test_takes_the_rate_of_the_year_the_beskattningsar_ends_in(self) -> None:
    assert rf(1_000_000, period_start="2025-07-01", period_end="2026-06-30").r30 == 85_500

  def test_computes_nothing_for_a_year_whose_rate_is_not_known_yet_and_says_so(self) -> None:
    result = rf(1_000_000, **year(2027))
    assert (result.r30, result.r31, result.sparat_till_nasta_ar, result.items) == (0, 0, 0, [])
    assert re.search("inkomstår 2027 är inte känd", result.warnings[0])
    # No räntefördelning applies between -500 000 and 0 kr: nothing to say.
    assert rf(-100_000, **year(2027)).warnings == []

  def test_drops_the_ore(self) -> None:
    # 333 333 x 7,96 % = 26 533,31
    assert rf(333_333).r30 == 26_533


class TestR30IsAtMostR29:
  def test_caps_the_deduction_at_the_result_before_rantefordelning_and_saves_the_rest(self) -> None:
    # Skatteverket: "Avdrag får inte överstiga inkomst".
    result = rf(1_000_000, result_before_rantefordelning=50_000)
    assert (result.r30, result.sparat_till_nasta_ar, result.kapitalunderlag_required) == (50_000, 29_600, True)
    assert "sparas till nästa år" in " ".join(result.items[0]["warnings"])

  def test_deducts_nothing_on_a_loss_and_saves_the_whole_fordelningsbelopp(self) -> None:
    result = rf(1_000_000, result_before_rantefordelning=-20_000)
    assert (result.r30, result.sparat_till_nasta_ar, result.kapitalunderlag_required) == (0, 79_600, True)


class TestSparatFordelningsbelopp:
  def test_uses_the_sparat_belopp_on_top_of_the_years(self) -> None:
    # Skatteverket: Håkan, 8 756 + 10 000 = 18 756. Kapitalunderlag 100 000 plus the sparat 10 000, as on SKV 2196.
    result = rf(110_000, sparat_fordelningsbelopp=10_000)
    assert (result.r30, result.sparat_till_nasta_ar) == (18_756, 0)

  def test_uses_a_sparat_belopp_with_a_negative_kapitalunderlag_from_2025(self) -> None:
    result = rf(-100_000, sparat_fordelningsbelopp=20_000)
    assert (result.r30, result.r31, result.sparat_till_nasta_ar) == (20_000, 0, 0)

  def test_carries_an_unused_sparat_belopp_forward_with_the_years(self) -> None:
    result = rf(110_000, sparat_fordelningsbelopp=10_000, result_before_rantefordelning=5_000)
    assert (result.r30, result.sparat_till_nasta_ar) == (5_000, 13_756)


class TestLimits:
  @pytest.mark.parametrize("kapitalunderlag", [0, -100_000, NEGATIVE_THRESHOLD])
  def test_returns_nothing_between_0_and_the_negative_threshold(self, kapitalunderlag: int) -> None:
    assert rf(kapitalunderlag) == RantefordelningResult()

  def test_keeps_the_50_000_kr_limits_for_a_beskattningsar_that_began_before_2025(self) -> None:
    assert rf(40_000, **year(2024)).items == []
    assert rf(100_000, **year(2024)).r30 == 8_620
    assert rf(-60_000, **year(2024)).r31 == 2_172


class TestJamkning:
  def test_counts_the_calendar_months_of_the_beskattningsar(self) -> None:
    assert beskattningsar_months("2025-01-01", "2025-12-31") == 12
    assert beskattningsar_months("2025-04-01", "2025-12-31") == 9
    assert beskattningsar_months("2025-05-01", "2026-12-31") == 20

  def test_takes_9_12_of_the_fordelningsbelopp_for_a_nine_month_year(self) -> None:
    # Skatteverket: 120 000 x 9 / 12.
    result = rf(1_000_000, **NINE_MONTHS)
    assert result.r30 == 59_700
    assert "9 av 12 månader" in result.items[0]["description"]

  def test_jamkar_the_negative_one_the_same_way(self) -> None:
    assert rf(-1_000_000, **NINE_MONTHS).r31 == 22_200


def test_the_card_names_ink1_punkt_11_1_for_r30_and_11_2_for_r31_not_an_old_t4_field() -> None:
  positive, negative = rf(1_000_000).items[0]["description"], rf(-1_000_000).items[0]["description"]
  assert "punkt 11.1" in positive
  assert "punkt 11.2" in negative
  assert "T4" not in positive + negative
