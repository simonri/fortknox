"""Port of src/lib/transactions/__tests__/underlag-read.test.ts (22): api.transactions.underlag_read (ported early by
banking.api.02). Pure functions; invoicing's getVatTreatmentForRate is faked with its TS behaviour while it is a stub
(the banking conftest's autouse owner fakes)."""

from typing import Any

import pytest
from api.bookkeeping.booking_templates import get_template_by_id
from api.transactions.underlag_read import (
  UNDERLAG_PROMPT_THRESHOLD_SEK,
  needs_underlag_prompt,
  read_underlag_facts,
  template_vat_mismatch,
  vat_disagrees,
  vat_treatment_after_account_change,
)


class TestReadUnderlagFacts:
  def test_reads_supplier_date_totals_and_kind_from_an_extraction(self) -> None:
    facts = read_underlag_facts(
      {
        "documentKind": "receipt",
        "supplier": {"name": "Vercel Inc."},
        "invoice": {"invoiceDate": "2026-09-01", "currency": "USD"},
        "totals": {"subtotal": 100, "vatAmount": "25", "total": 125},
      }
    )
    assert facts == {
      "supplier": "Vercel Inc.",
      "date": "2026-09-01",
      "total": 125,
      "subtotal": 100,
      "vat_amount": 25,
      "vat_rate": None,
      "currency": "USD",
      "kind": "receipt",
    }

  def test_returns_null_for_nothing_and_for_an_extraction_with_nothing_in_it(self) -> None:
    assert read_underlag_facts(None) is None
    assert read_underlag_facts("x") is None
    assert read_underlag_facts({"totals": {}}) is None

  def test_treats_an_unreadable_amount_as_unknown_not_zero(self) -> None:
    facts = read_underlag_facts({"totals": {"vatAmount": "n/a", "total": 10}})
    assert facts is not None
    assert facts["vat_amount"] is None


def rate(extraction: dict[str, Any]) -> Any:
  facts = read_underlag_facts(extraction)
  return facts["vat_rate"] if facts is not None else None


class TestVatRate:
  def test_reads_the_one_rate_the_vat_breakdown_charges(self) -> None:
    assert rate({"totals": {"vatAmount": 200}, "vatBreakdown": [{"rate": 25, "base": 800, "amount": 200}]}) == 25

  def test_ignores_breakdown_rows_that_charge_nothing(self) -> None:
    breakdown = [{"rate": 25, "base": 0, "amount": 0}, {"rate": 6, "base": 500, "amount": 30}]
    assert rate({"totals": {"vatAmount": 30}, "vatBreakdown": breakdown}) == 6

  def test_states_no_single_rate_for_several_rates_or_a_rate_that_is_not_swedish(self) -> None:
    mixed = [{"rate": 25, "base": 80, "amount": 20}, {"rate": 12, "base": 100, "amount": 12}]
    assert rate({"totals": {"vatAmount": 32}, "vatBreakdown": mixed}) is None
    assert rate({"totals": {"vatAmount": 19}, "vatBreakdown": [{"rate": 19, "base": 100, "amount": 19}]}) is None

  def test_falls_back_to_the_line_rates_only_when_the_document_charges_moms(self) -> None:
    line_items = [
      {"description": "Idrottsmassage 60 min", "quantity": 1, "unitPrice": 800, "lineTotal": 800, "vatRate": 25},
      {"description": "Pant", "quantity": 1, "unitPrice": 1, "lineTotal": 1, "vatRate": None},
    ]
    assert rate({"totals": {"vatAmount": 200}, "vatBreakdown": [], "lineItems": line_items}) == 25
    # A reverse-charge invoice names a rate on its lines but charges none.
    assert rate({"totals": {"vatAmount": 0}, "vatBreakdown": [], "lineItems": line_items}) is None
    assert rate({"totals": {"vatAmount": None, "total": 801}, "lineItems": line_items}) is None

  def test_reads_an_older_decimal_rate_as_a_percent(self) -> None:
    assert rate({"totals": {"vatAmount": 12}, "vatBreakdown": [{"rate": 0.12, "base": 100, "amount": 12}]}) == 12


def change(**overrides: Any) -> str:
  args: dict[str, Any] = {"account": "7699", "current": "reduced_6", "underlag_rate": None, **overrides}
  return vat_treatment_after_account_change(**args)


class TestVatTreatmentAfterAccountChange:
  def test_books_the_underlag_s_rate_not_the_6_the_friskvard_default_carried(self) -> None:
    assert change(current="reduced_6", underlag_rate=25) == "standard_25"

  def test_replaces_the_no_moms_a_liability_account_left_behind(self) -> None:
    # The assistant proposed 2893 (no moms); the person moved it to 7699.
    assert change(current="exempt", underlag_rate=25) == "standard_25"

  def test_maps_each_swedish_rate_and_ignores_any_other(self) -> None:
    assert change(current="standard_25", underlag_rate=12) == "reduced_12"
    assert change(current="standard_25", underlag_rate=6) == "reduced_6"
    assert change(current="standard_25", underlag_rate=19) == "standard_25"

  def test_gives_a_balance_sheet_account_no_moms_whatever_the_underlag_says(self) -> None:
    assert change(account="2893", current="standard_25", underlag_rate=25) == "exempt"

  def test_keeps_the_carry_over_without_an_underlag_rate(self) -> None:
    assert change(current="reduced_6", underlag_rate=None) == "reduced_6"
    assert change(current="exempt") == "exempt"

  def test_leaves_a_rate_the_person_picked_by_hand_and_cross_border_treatments_alone(self) -> None:
    assert change(current="reduced_12", underlag_rate=25, chosen_by_hand=True) == "reduced_12"
    assert change(current="reverse_charge", underlag_rate=25) == "reverse_charge"
    assert change(current="export", underlag_rate=25) == "export"

  def test_changes_nothing_for_a_company_that_is_not_vat_registered(self) -> None:
    assert change(current="exempt", underlag_rate=25, vat_registered=False) == "exempt"
    assert change(current="exempt", underlag_rate=25, vat_registered=True) == "standard_25"


def template(vat_treatment: str | None, **extra: Any) -> dict[str, Any]:
  return {"vat_treatment": vat_treatment, "deductibility": "full", "default_private": False, **extra}


@pytest.fixture
def friskvard() -> Any:
  found = get_template_by_id("personnel_wellness")
  assert found is not None
  return found


class TestTemplateVatMismatch:
  def test_names_both_rates_when_friskvard_books_6_against_an_underlag_stating_25(self, friskvard: Any) -> None:
    assert template_vat_mismatch(template=friskvard, underlag_rate=25) == {"underlag": 25, "template": 6}
    assert template_vat_mismatch(template=template("standard_25"), underlag_rate=12) == {"underlag": 12, "template": 25}

  def test_says_nothing_when_the_template_books_the_rate_the_underlag_states(self, friskvard: Any) -> None:
    assert template_vat_mismatch(template=friskvard, underlag_rate=6) is None
    assert template_vat_mismatch(template=template("standard_25"), underlag_rate=25) is None

  def test_says_nothing_without_one_swedish_rate_on_the_underlag(self, friskvard: Any) -> None:
    assert template_vat_mismatch(template=friskvard, underlag_rate=None) is None
    assert template_vat_mismatch(template=friskvard, underlag_rate=19) is None

  def test_says_nothing_for_a_template_whose_treatment_is_not_a_plain_swedish_rate(self) -> None:
    for treatment in ("reverse_charge", "export", "exempt", None):
      assert template_vat_mismatch(template=template(treatment), underlag_rate=25) is None, treatment

  def test_says_nothing_when_the_template_books_no_moms_line_at_all(self, friskvard: Any) -> None:
    # No template behind the review: an account or counterpart booking.
    assert template_vat_mismatch(template=None, underlag_rate=25) is None
    # A company that is not VAT-registered books a rate-bearing template as exempt.
    assert template_vat_mismatch(template=friskvard, underlag_rate=25, vat_registered=False) is None
    assert template_vat_mismatch(template=friskvard, underlag_rate=25, vat_registered=True) == {"underlag": 25, "template": 6}
    assert template_vat_mismatch(template=template("reduced_6", deductibility="non_deductible"), underlag_rate=25) is None
    assert template_vat_mismatch(template=template("reduced_6", default_private=True), underlag_rate=25) is None


class TestNeedsUnderlagPrompt:
  def test_asks_above_the_threshold_in_either_direction_never_without_an_amount(self) -> None:
    assert needs_underlag_prompt(UNDERLAG_PROMPT_THRESHOLD_SEK) is True
    assert needs_underlag_prompt(-1230.97) is True
    assert needs_underlag_prompt(-45) is False
    assert needs_underlag_prompt(None) is False


class TestVatDisagrees:
  def test_ignores_rounding_and_unknown_sides(self) -> None:
    assert vat_disagrees(246.19, 246.2) is False
    assert vat_disagrees(200, 246.19) is True
    assert vat_disagrees(None, 246.19) is False
