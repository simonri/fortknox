"""Port of src/lib/salary/__tests__/benefits.test.ts (4 cases): the cykelförmån. The whole input space is pinned by the
parity fixture tests/parity/salary/calculate_bike_benefit."""

from api.salary.benefits import BIKE_BENEFIT_TAX_FREE_ALLOWANCE, calculate_bike_benefit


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
