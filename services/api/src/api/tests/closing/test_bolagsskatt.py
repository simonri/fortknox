"""Port of src/lib/bokslut/__tests__/bolagsskatt-calculator.test.ts (11 cases)."""

from decimal import Decimal
from typing import Any

import pytest
from api.closing.bolagsskatt import calculate_bolagsskatt


def tax_on(result: Any, **adjustments: Any) -> dict[str, Any]:
  return calculate_bolagsskatt({"result_before_tax": result, "manual_adjustments": adjustments})


def test_applies_20_6_percent_to_a_positive_result_and_posts_8910_2512() -> None:
  result = calculate_bolagsskatt({"result_before_tax": 500_000})
  assert result["amount"] == 103_000
  assert [(line["account_number"], line["debit_amount"], line["credit_amount"]) for line in result["lines"]] == [
    ("8910", 103_000, 0),
    ("2512", 0, 103_000),
  ]


def test_returns_a_zero_amount_proposal_for_a_loss_year() -> None:
  result = tax_on(-50_000)
  assert (result["amount"], result["lines"]) == (0, [])
  assert "förlust" in result["description"]


@pytest.mark.parametrize(
  ("result", "adjustments", "tax"),
  [
    pytest.param(100_000, {"non_deductible_expenses": 50_000}, 30_900, id="adds non-deductible expenses"),
    pytest.param(100_000, {"non_taxable_income": 40_000}, 12_360, id="subtracts non-taxable income"),
    pytest.param(200_000, {"schablonintakt_periodiseringsfond": 3_000}, 41_818, id="adds the schablonintäkt"),
    pytest.param(750_000, {"schablonintakt_periodiseringsfond": 3_000}, 155_118, id="combines the result with manual adjustments"),
  ],
)
def test_adjusts_the_taxable_result(result: int, adjustments: dict[str, int], tax: int) -> None:
  assert tax_on(result, **adjustments)["amount"] == tax


def test_deducts_the_prior_year_deficit_before_applying_the_rate() -> None:
  # INK2S 4.14 a: 500 000 - 120 000 = 380 000 taxable, 20.6 % = 78 280.
  result = tax_on(500_000, deficit_carryforward=120_000)
  assert result["amount"] == 78_280
  assert (result["computation"]["deficitCarryforward"], result["computation"]["taxableResult"]) == (120_000, 380_000)


def test_books_no_tax_when_the_prior_year_deficit_exceeds_the_result() -> None:
  result = tax_on(100_000, deficit_carryforward=150_000)
  assert (result["amount"], result["lines"]) == (0, [])
  assert (result["computation"]["taxableResult"], result["computation"]["taxableResultClamped"]) == (-50_000, 0)


def test_calculates_the_tax_after_both_non_deductible_account_addbacks() -> None:
  result = tax_on(Decimal("592722.21"), non_deductible_expenses=2_994 + 2_250)
  assert (result["computation"]["taxableResultClamped"], result["amount"]) == (597_960, 123_180)


def test_rounds_the_taxable_result_down_to_a_whole_10_sek_before_applying_tax() -> None:
  result = tax_on(Decimal("100999.99"))
  assert (result["computation"]["taxableResultClamped"], result["amount"]) == (100_990, 20_804)


def test_rounds_the_corrected_result_after_excluding_skattekonto_interest() -> None:
  result = tax_on(412_346, non_taxable_income=4)
  computation = result["computation"]
  assert (computation["taxableResult"], computation["taxableResultClamped"], computation["taxAmount"]) == (412_342, 412_340, 84_942)
  assert result["amount"] == 84_942
