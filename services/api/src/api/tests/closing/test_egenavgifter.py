"""Port of src/lib/bokslut/__tests__/egenavgifter-calculator.test.ts (7 cases)."""

import re

import pytest
from api.closing.enskild_firma.egenavgifter import calculate_egenavgifter


@pytest.mark.parametrize(("category", "expected"), [("full", 50_000), ("pensioner", 20_000), ("passive", 40_000)])
def test_the_schablonavdrag_of_each_category(category: str, expected: int) -> None:
  result = calculate_egenavgifter({"surplus_before_egenavgifter": 200_000, "category": category})
  assert (result["amount"], result["ne_ruta"]) == (expected, "R43")


def test_takes_the_schablon_of_r42_as_given_the_r40_r41_avstamning_is_already_in_it() -> None:
  # R42 = 200 000 + 30 000 (R40) - 25 000 (R41) = 205 000, summed by the preview (test_pg_ef_declaration_preview.py).
  result = calculate_egenavgifter({"surplus_before_egenavgifter": 205_000, "category": "full"})
  assert result["amount"] == 51_250
  assert (result["computation"]["surplusBeforeEgenavgifter"], result["computation"]["schablonavdrag"]) == (205_000, 51_250)


def test_drops_the_ore_of_the_schablon() -> None:
  # SFL 22 kap 1 §: 25 % of 100 003 = 25 000,75
  assert calculate_egenavgifter({"surplus_before_egenavgifter": 100_003})["amount"] == 25_000


def test_returns_0_on_a_loss_year_and_warns() -> None:
  result = calculate_egenavgifter({"surplus_before_egenavgifter": -10_000, "category": "full"})
  assert result["amount"] == 0
  assert any(re.search("inget överskott", warning, re.I) for warning in result["warnings"])


def test_surfaces_the_nedsattning_hint_for_an_active_surplus_over_40_000() -> None:
  assert any("7,5" in warning for warning in calculate_egenavgifter({"surplus_before_egenavgifter": 100_000, "category": "full"})["warnings"])
