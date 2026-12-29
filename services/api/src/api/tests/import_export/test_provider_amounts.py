"""Port of src/lib/providers/__tests__/amounts.test.ts."""

from decimal import Decimal

import pytest
from api.migration_providers.amounts import line_vat_from_percent, multiply_if_both_present, read_number, resolve_vat_triple, sum_line_vat

D = Decimal


class TestReadNumber:
  def test_returns_the_first_present_candidate_in_order(self) -> None:
    assert read_number({"b": 2, "a": 1}, ["a", "b"]) == 1
    assert read_number({"b": 2}, ["a", "b"]) == 2

  def test_distinguishes_an_absent_field_from_a_zero_one(self) -> None:
    assert read_number({"Net": 0}, ["Net"]) == 0
    assert read_number({}, ["Net"]) is None

  def test_coerces_string_serialised_decimals(self) -> None:
    assert read_number({"net_amount": "1476.00"}, ["net_amount"]) == 1476

  def test_skips_nulls_empty_strings_and_non_numerics_rather_than_reading_them_as_0(self) -> None:
    assert read_number({"a": None, "b": "", "c": "n/a", "d": 5}, ["a", "b", "c", "d"]) == 5
    assert read_number({"a": None}, ["a"]) is None

  def test_tolerates_a_missing_payload(self) -> None:
    assert read_number(None, ["a"]) is None


class TestResolveVatTriple:
  def test_completes_vat_from_a_stated_net(self) -> None:
    assert resolve_vat_triple(gross=D(1845000), net=D(1476000)) == (1476000, 369000)

  def test_completes_the_net_from_a_stated_vat(self) -> None:
    assert resolve_vat_triple(gross=D(1845000), vat=D(369000)) == (1476000, 369000)

  def test_passes_both_through_when_both_are_stated_and_they_agree(self) -> None:
    assert resolve_vat_triple(gross=D(100), net=D(80), vat=D(20)) == (80, 20)

  def test_keeps_net_plus_vat_equal_to_gross_when_the_provider_states_three_that_disagree(self) -> None:
    """Fortnox's `Total` is after öresavrundning while Net + TotalVAT is not. Passed through as stated, the receivable
    would sit a few öre off what the customer owes, with the verifikat still balancing so nothing flags it."""
    resolved = resolve_vat_triple(gross=D(1250), net=D("1000.4"), vat=D(250))
    assert resolved == (1000, 250)

  def test_resolves_nothing_from_a_gross_alone(self) -> None:
    """net = gross and VAT = 0 would be an invention, not a default."""
    assert resolve_vat_triple(gross=D(1845000)) == (None, None)

  def test_treats_a_genuine_zero_vat_as_an_answer_not_as_absence(self) -> None:
    assert resolve_vat_triple(gross=D(1000), vat=D(0)) == (1000, 0)


class TestSumLineVat:
  def test_sums_when_every_line_carries_an_amount(self) -> None:
    assert sum_line_vat([{"taxAmount": {"value": 250}}, {"taxAmount": {"value": 60}}]) == 310

  def test_refuses_a_partial_sum_when_any_line_is_missing_its_vat(self) -> None:
    assert sum_line_vat([{"taxAmount": {"value": 250}}, {}]) is None

  def test_returns_nothing_for_no_lines(self) -> None:
    assert sum_line_vat([]) is None


class TestLineVatFromPercent:
  @pytest.mark.parametrize("rate", [25, 0.25])
  def test_accepts_both_unit_conventions(self, rate: float) -> None:
    assert line_vat_from_percent(1000, rate) == 250

  def test_computes_0_for_a_stated_0_percent_rate(self) -> None:
    assert line_vat_from_percent(1000, 0) == 0

  def test_returns_nothing_for_an_unstated_rate_rather_than_assuming_one(self) -> None:
    assert line_vat_from_percent(1000, None) is None

  def test_rounds_to_ore_without_drift(self) -> None:
    assert line_vat_from_percent(D("333.33"), 25) == D("83.33")


class TestMultiplyIfBothPresent:
  def test_multiplies_when_both_factors_are_known(self) -> None:
    assert multiply_if_both_present(100, 3) == 300

  def test_returns_nothing_when_either_factor_is_missing(self) -> None:
    assert multiply_if_both_present(100, None) is None
    assert multiply_if_both_present(None, 3) is None


def test_completes_a_triple_in_the_doubles_the_ts_subtracted_in() -> None:
  # 10.075 - 7 is 3.0749999999999993 as a double, so the öre rounding goes down.
  assert resolve_vat_triple(gross=Decimal("10.075"), vat=Decimal(7)).net == Decimal("3.07")
  assert resolve_vat_triple(gross=Decimal("10.075"), net=Decimal(7)).vat == Decimal("3.07")
