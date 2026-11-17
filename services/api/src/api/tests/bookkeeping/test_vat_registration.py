"""Port of src/lib/bookkeeping/__tests__/vat-registration.test.ts (11 cases): api.bookkeeping.vat_registration.

JS `undefined` and `null` both arrive as None in Python, so the TS's [true, null, undefined] loops run over
(True, None).
"""

import re

from api.bookkeeping.vat_registration import (
  NO_VAT_TREATMENT,
  fold_seller_vat_into_cost,
  is_not_vat_registered,
  seller_vat_as_cost_note,
  seller_vat_is_cost,
  vat_treatment_for_registration,
)


class TestVatTreatmentForRegistration:
  def test_leaves_every_treatment_untouched_for_true_null_and_undefined(self) -> None:
    for flag in (True, None):
      for treatment in ("standard_25", "reduced_12", "reduced_6", "reverse_charge", "export", "exempt", None):
        assert vat_treatment_for_registration(treatment, flag) == treatment

  def test_resolves_a_rate_bearing_treatment_to_exempt_for_an_explicit_false(self) -> None:
    assert NO_VAT_TREATMENT == "exempt"
    assert vat_treatment_for_registration("standard_25", False) == "exempt"
    assert vat_treatment_for_registration("reduced_12", False) == "exempt"
    assert vat_treatment_for_registration("reduced_6", False) == "exempt"

  def test_keeps_reverse_charge_export_exempt_and_no_treatment_for_an_explicit_false(self) -> None:
    assert vat_treatment_for_registration("reverse_charge", False) == "reverse_charge"
    assert vat_treatment_for_registration("export", False) == "export"
    assert vat_treatment_for_registration("exempt", False) == "exempt"
    assert vat_treatment_for_registration(None, False) is None

  def test_is_not_vat_registered_is_true_only_for_an_explicit_false(self) -> None:
    assert is_not_vat_registered(False) is True
    assert is_not_vat_registered(True) is False
    assert is_not_vat_registered(None) is False


class TestSellerVatIsCost:
  def test_holds_for_an_explicit_false_outside_reverse_charge_only(self) -> None:
    assert seller_vat_is_cost(False, False) is True
    assert seller_vat_is_cost(False, True) is False
    for flag in (True, None):
      assert seller_vat_is_cost(flag, False) is False
      assert seller_vat_is_cost(flag, True) is False


LINE = {"line_number": 1, "account_number": "5010", "quantity": 1, "unit_price": 2000, "line_total": 2000, "vat_rate": 0.25, "vat_amount": 500}


class TestFoldSellerVatIntoCost:
  def test_moves_the_seller_vat_onto_the_cost_line(self) -> None:
    result = fold_seller_vat_into_cost([LINE])
    assert result["lines"] == [{**LINE, "unit_price": 2500, "line_total": 2500, "vat_rate": 0, "vat_amount": 0}]
    assert result["sellerVat"] == 500

  def test_scales_the_unit_price_with_the_line(self) -> None:
    result = fold_seller_vat_into_cost([{**LINE, "quantity": 10, "unit_price": 100, "line_total": 1000, "vat_amount": 250}])
    line = result["lines"][0]
    assert (line["quantity"], line["unit_price"], line["line_total"], line["vat_rate"], line["vat_amount"]) == (10, 125, 1250, 0, 0)

  def test_keeps_a_line_without_vat_as_it_is_and_sums_the_moved_vat_per_line_to_the_ore(self) -> None:
    free = {**LINE, "account_number": "5710", "unit_price": 343, "line_total": 343, "vat_rate": 0, "vat_amount": 0}
    reduced = {**LINE, "unit_price": 100.1, "line_total": 100.1, "vat_rate": 0.12, "vat_amount": 12.01}
    result = fold_seller_vat_into_cost([free, reduced])
    assert result["lines"][0] is free
    second = result["lines"][1]
    assert (second["line_total"], second["unit_price"], second["vat_rate"], second["vat_amount"]) == (112.11, 112.11, 0, 0)
    assert result["sellerVat"] == 12.01

  def test_folds_a_discount_row_the_same_way(self) -> None:
    line = fold_seller_vat_into_cost([{**LINE, "unit_price": -100, "line_total": -100, "vat_amount": -25}])["lines"][0]
    assert (line["unit_price"], line["line_total"], line["vat_rate"], line["vat_amount"]) == (-125, -125, 0, 0)


class TestSellerVatAsCostNote:
  def test_names_the_registration_the_moved_vat_and_the_payable_on_2440(self) -> None:
    note = seller_vat_as_cost_note(500, 2500)
    assert re.search(r"not VAT-registered", note)
    assert "the seller's VAT 500 is added to the cost lines" in note
    assert "nothing is booked on 2641" in note
    assert "2440 is credited with 2500" in note

  def test_says_the_lines_carry_no_seller_vat_when_nothing_moved(self) -> None:
    assert "the lines carry no seller VAT" in seller_vat_as_cost_note(0, 2500)
