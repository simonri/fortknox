"""src/lib/vat/__tests__/supplier-invoice-line-checks.test.ts (the web copy runs the same cases:
apps/web/src/lib/vat/supplier-invoice-line-checks.test.ts), and vat-rate-unit.ts through it."""

import math
from decimal import Decimal
from typing import Any

import pytest
from api.vat.supplier_invoice_line_checks import (
  LEGAL_VAT_RATES,
  default_vat_rate_for_treatment,
  find_illegal_vat_rate_row,
  find_reverse_charge_account_warning_rows,
  find_unflagged_foreign_zero_vat_rows,
  is_foreign_supplier_type,
  is_legal_vat_rate,
  normalize_vat_rate_to_decimal,
  treatment_deducts_input_vat,
)
from api.vat.vat_rate_unit import normalize_vat_rate_to_fraction


def rates(*values: float) -> list[dict[str, Any]]:
  return [{"vat_rate": value} for value in values]


def accounts(*numbers: str) -> list[dict[str, Any]]:
  return [{"account_number": number} for number in numbers]


class TestLegalVatRates:
  def test_is_exactly_the_legal_swedish_set_as_decimal_fractions(self) -> None:
    assert LEGAL_VAT_RATES == (0.25, 0.12, 0.06, 0)


class TestIsLegalVatRate:
  @pytest.mark.parametrize("rate", [0.25, 0.12, 0.06, 0, Decimal("0.12")])
  def test_accepts(self, rate: Any) -> None:
    assert is_legal_vat_rate(rate) is True

  @pytest.mark.parametrize("rate", [0.13, 0.17, 0.2, 0.1, 1, -0.25])
  def test_rejects(self, rate: float) -> None:
    assert is_legal_vat_rate(rate) is False

  def test_accepts_a_rate_produced_the_way_the_form_parses_free_text(self) -> None:
    # VatRateCell stores parsed-percent / 100; the division must land exactly on the preset double.
    assert is_legal_vat_rate(12 / 100)
    assert is_legal_vat_rate(6 / 100)
    assert is_legal_vat_rate(25 / 100)


class TestNormalizeVatRateToDecimal:
  @pytest.mark.parametrize(("percent", "decimal"), [(25, 0.25), (12, 0.12), (6, 0.06)])
  def test_converts_percent_integers(self, percent: int, decimal: float) -> None:
    assert normalize_vat_rate_to_decimal(percent) == decimal

  @pytest.mark.parametrize("rate", [0, 0.06, 0.12, 0.25])
  def test_passes_already_decimal_rates_through_unchanged(self, rate: float) -> None:
    assert normalize_vat_rate_to_decimal(rate) == rate

  @pytest.mark.parametrize("rate", [19, 20, 0.19, 0.2, 1, 100, -0.25, -25])
  def test_maps_non_statutory_rates_to_0(self, rate: float) -> None:
    assert normalize_vat_rate_to_decimal(rate) == 0

  def test_maps_missing_or_non_finite_input_to_0(self) -> None:
    assert [normalize_vat_rate_to_decimal(rate) for rate in (None, math.nan, math.inf)] == [0, 0, 0]


class TestNormalizeVatRateToFraction:
  @pytest.mark.parametrize(("percent", "fraction"), [(25, 0.25), (19, 0.19), (12, 0.12), (6, 0.06), (100, 1)])
  def test_converts_percent_shaped_rates(self, percent: int, fraction: float) -> None:
    assert normalize_vat_rate_to_fraction(percent) == fraction

  @pytest.mark.parametrize("rate", [0, 0.06, 0.12, 0.19, 0.24995, 0.25, 1])
  def test_preserves_already_fractional_rates(self, rate: float) -> None:
    assert normalize_vat_rate_to_fraction(rate) == rate

  @pytest.mark.parametrize("rate", [-25, -0.25, 101, math.nan, math.inf])
  def test_maps_out_of_range_values_to_0(self, rate: float) -> None:
    assert normalize_vat_rate_to_fraction(rate) == 0

  def test_maps_missing_input_to_0(self) -> None:
    assert normalize_vat_rate_to_fraction(None) == 0


class TestFindIllegalVatRateRow:
  def test_returns_minus_1_when_every_line_is_legal(self) -> None:
    assert find_illegal_vat_rate_row(rates(0.25, 0.12, 0)) == -1

  def test_returns_minus_1_for_an_empty_list(self) -> None:
    assert find_illegal_vat_rate_row([]) == -1

  def test_returns_the_index_of_the_first_illegal_line(self) -> None:
    assert find_illegal_vat_rate_row(rates(0.25, 0.13, 0.17)) == 1

  def test_flags_a_13_percent_rate_typed_into_the_free_text_cell(self) -> None:
    assert find_illegal_vat_rate_row(rates(13 / 100)) == 0


class TestFindReverseChargeAccountWarningRows:
  def test_flags_class_1_and_class_6_accounts(self) -> None:
    assert find_reverse_charge_account_warning_rows(accounts("1930", "4010", "6540")) == [0, 2]

  def test_does_not_flag_the_expected_cost_accounts(self) -> None:
    assert find_reverse_charge_account_warning_rows(accounts("4515", "5420")) == []

  def test_skips_rows_without_an_account(self) -> None:
    assert find_reverse_charge_account_warning_rows(accounts("", "1220")) == [1]

  def test_returns_an_empty_list_for_no_items(self) -> None:
    assert find_reverse_charge_account_warning_rows([]) == []

  def test_treats_account_numbers_as_strings_not_numbers(self) -> None:
    assert find_reverse_charge_account_warning_rows(accounts("1680", "6072", "7010")) == [0, 1]


class TestIsForeignSupplierType:
  def test_is_true_for_a_business_in_the_eu_or_outside_it_and_for_nothing_else(self) -> None:
    assert is_foreign_supplier_type("eu_business") is True
    assert is_foreign_supplier_type("non_eu_business") is True
    assert not any(is_foreign_supplier_type(supplier_type) for supplier_type in ("swedish_business", "individual", None))


class TestFindUnflaggedForeignZeroVatRows:
  def test_flags_every_0_percent_line_on_an_eu_supplier_invoice_with_reverse_charge_off(self) -> None:
    assert find_unflagged_foreign_zero_vat_rows(rates(0, 0.25, 0), False, "eu_business") == [0, 2]

  def test_flags_a_0_percent_line_on_a_non_eu_supplier_invoice(self) -> None:
    # The form auto-ticks reverse charge for eu_business but not for non_eu_business, so this is the case that slips through.
    assert find_unflagged_foreign_zero_vat_rows(rates(0), False, "non_eu_business") == [0]

  def test_stays_silent_for_a_swedish_supplier_at_0_percent(self) -> None:
    # Bankavgift, försäkring, hyra: a genuine exemption that belongs in no ruta at all.
    assert find_unflagged_foreign_zero_vat_rows(rates(0), False, "swedish_business") == []

  def test_stays_silent_when_reverse_charge_is_already_on(self) -> None:
    assert find_unflagged_foreign_zero_vat_rows(rates(0, 0), True, "eu_business") == []
    assert find_unflagged_foreign_zero_vat_rows(rates(0, 0), True, "non_eu_business") == []

  def test_stays_silent_before_a_supplier_is_picked(self) -> None:
    assert find_unflagged_foreign_zero_vat_rows(rates(0), False, None) == []
    assert find_unflagged_foreign_zero_vat_rows(rates(0), False, "") == []

  def test_stays_silent_when_the_foreign_supplier_charged_vat_on_every_line(self) -> None:
    assert find_unflagged_foreign_zero_vat_rows(rates(0.25, 0.12, 0.06), False, "eu_business") == []

  def test_returns_an_empty_list_for_no_items(self) -> None:
    assert find_unflagged_foreign_zero_vat_rows([], False, "eu_business") == []

  def test_ignores_an_unknown_supplier_type_rather_than_guessing_it_is_foreign(self) -> None:
    assert find_unflagged_foreign_zero_vat_rows(rates(0), False, "private_person") == []


class TestTreatmentDeductsInputVat:
  """Issue #2553: a supplier invoice's vat_treatment decides whether any ingående moms exists to deduct, and what rate an
  omitted line rate means."""

  def test_is_false_for_the_treatments_that_carry_no_swedish_moms_on_a_purchase(self) -> None:
    assert treatment_deducts_input_vat("exempt") is False
    assert treatment_deducts_input_vat("export") is False

  def test_is_true_for_the_treatments_whose_invoices_carry_debiterad_moms(self) -> None:
    assert all(treatment_deducts_input_vat(treatment) for treatment in ("standard_25", "reduced_12", "reduced_6"))

  def test_leaves_reverse_charge_to_the_reverse_charge_flag(self) -> None:
    assert treatment_deducts_input_vat("reverse_charge") is True

  def test_treats_a_missing_treatment_as_the_historical_default(self) -> None:
    assert treatment_deducts_input_vat(None) is True


class TestDefaultVatRateForTreatment:
  def test_derives_the_statutory_rate_per_treatment(self) -> None:
    assert [default_vat_rate_for_treatment(t) for t in ("standard_25", "reduced_12", "reduced_6")] == [0.25, 0.12, 0.06]

  def test_derives_0_wherever_the_supplier_charges_no_swedish_moms(self) -> None:
    assert [default_vat_rate_for_treatment(t) for t in ("exempt", "export", "reverse_charge")] == [0, 0, 0]

  def test_keeps_25_percent_for_an_unset_treatment(self) -> None:
    assert default_vat_rate_for_treatment(None) == 0.25

  def test_only_ever_returns_a_legal_swedish_rate(self) -> None:
    for treatment in ("standard_25", "reduced_12", "reduced_6", "reverse_charge", "export", "exempt", "nonsense"):
      assert is_legal_vat_rate(default_vat_rate_for_treatment(treatment))
