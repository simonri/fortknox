"""Port of src/lib/invoices/__tests__/invoice-matching-swish-phone.test.ts (40 cases): the payer's mobile number in the
bank text counts as the customer.

Fictional numbers only: PTS reserves 070-174 06 05 to 070-174 06 99 for fiction. The Swish ids below are made up."""

from typing import Any

import pytest
from api.invoices.invoice_matching import (
  InvoiceMatchPool,
  best_invoice_match,
  calculate_match_score,
  customer_phone_matches,
  match_invoice_candidates,
  normalize_swedish_mobile,
  swedish_mobile_numbers_in,
)

PAYER = "+46701740605"
OTHER = "+46701740650"
SWISH_ID = "1234567890123456"


def swish_row(phone: str, **overrides: Any) -> dict[str, Any]:
  """The dominant Enable Banking Swish shape: phone, Swish id, "Swish", phone."""
  return {
    "amount": 500,
    "currency": "SEK",
    "description": f"{phone}    {SWISH_ID} Swish {phone}",
    "merchant_name": None,
    "reference": None,
    "cash_account_id": None,
    **overrides,
  }


def open_invoice(invoice_id: str, invoice_number: str, name: str, phone: str | None) -> dict[str, Any]:
  return {
    "id": invoice_id,
    "invoice_number": invoice_number,
    "total": 500,
    "remaining_amount": 500,
    "status": "sent",
    "currency": "SEK",
    "customer": {"name": name, "phone": phone},
  }


ANNA = open_invoice("a", "F-2026101", "Anna Exempel", "070-174 06 05")


class TestSwedishMobileNumbersIn:
  @pytest.mark.parametrize(
    "written",
    [
      "+46701740605",
      "+46 70 174 06 05",
      "+46 70-174 06 05",
      "0046701740605",
      "0046 70 174 06 05",
      "0701740605",
      "070-174 06 05",
      "070-1740605",
      "46701740605",
    ],
  )
  def test_reads_every_way_of_writing_it_as_the_same_number(self, written: str) -> None:
    assert swedish_mobile_numbers_in(f"Swish från {written} tack") == [PAYER]

  def test_reads_both_phones_in_the_enable_banking_shape_and_nothing_from_the_swish_id(self) -> None:
    assert swedish_mobile_numbers_in(f"{PAYER}    {SWISH_ID} Swish {PAYER}") == [PAYER, PAYER]

  def test_reads_sebs_swish_text_the_number_with_a_bare_country_code(self) -> None:
    # crm#1399: SEB's whole bank text for an incoming Swish.
    assert swedish_mobile_numbers_in("46701740605") == [PAYER]

  @pytest.mark.parametrize(
    "written",
    [
      pytest.param("Swish 9070174060512345", id="a Swish id holding the digits"),
      pytest.param("Swish 0701740605123456", id="a Swish id starting with the digits"),
      pytest.param("0046701740605123", id="a Swish id starting with 0046 and the digits"),
      pytest.param("4670174060512345", id="a Swish id starting with 46 and the digits"),
      pytest.param("1246701740605345", id="a Swish id holding 46 and the digits"),
      pytest.param("46 70 174 06 05", id="a bare country code with separators"),
      pytest.param("120701740605", id="a longer digit run"),
      pytest.param("070 174 06 0", id="too few digits"),
      pytest.param("08-123 456 78", id="a landline"),
    ],
  )
  def test_never_reads_these_as_a_number(self, written: str) -> None:
    assert swedish_mobile_numbers_in(written) == []

  def test_returns_nothing_for_an_empty_text(self) -> None:
    assert swedish_mobile_numbers_in(None) == []
    assert swedish_mobile_numbers_in("") == []


class TestNormalizeSwedishMobile:
  @pytest.mark.parametrize("stored", ["070-174 06 05", "0701740605", "+46 70 174 06 05", "+46 (0)70 174 06 05", "0046 70 174 06 05", "46701740605"])
  def test_normalises(self, stored: str) -> None:
    assert normalize_swedish_mobile(stored) == PAYER

  def test_returns_none_for_a_landline_a_blank_or_a_missing_phone(self) -> None:
    assert normalize_swedish_mobile("08-123 456 78") is None
    assert normalize_swedish_mobile("") is None
    assert normalize_swedish_mobile(None) is None


class TestCustomerPhoneMatches:
  BLANK = {"description": "Inbetalning", "merchant_name": None, "reference": None}

  def test_finds_the_phone_in_description_merchant_name_or_reference(self) -> None:
    assert customer_phone_matches("070-174 06 05", {**self.BLANK, "description": f"Swish {PAYER}"}) is True
    assert customer_phone_matches("070-174 06 05", {**self.BLANK, "merchant_name": "0701740605"}) is True
    assert customer_phone_matches("070-174 06 05", {**self.BLANK, "reference": "+46 70 174 06 05"}) is True

  def test_does_not_match_another_number_or_a_swish_id_holding_the_digits(self) -> None:
    assert customer_phone_matches("070-174 06 05", {**self.BLANK, "description": f"Swish {OTHER}"}) is False
    assert customer_phone_matches("070-174 06 05", {**self.BLANK, "description": "Swish 9070174060512345"}) is False


class TestCalculateMatchScoreWithASwishPhone:
  def test_lifts_an_exact_amount_to_the_customer_tier_when_the_phone_matches(self) -> None:
    assert calculate_match_score(swish_row(PAYER), ANNA) == {
      "confidence": 0.95,
      "matchReason": "Exakt belopp (500 SEK) och kundens telefonnummer matchar",
    }

  def test_lifts_an_exact_amount_to_the_customer_tier_on_sebs_swish_text(self) -> None:
    assert calculate_match_score(swish_row(PAYER, description="46701740605"), ANNA) == {
      "confidence": 0.95,
      "matchReason": "Exakt belopp (500 SEK) och kundens telefonnummer matchar",
    }

  def test_lifts_a_fuzzy_amount_to_the_customer_tier_when_the_phone_matches(self) -> None:
    assert calculate_match_score(swish_row(PAYER, amount=496), ANNA) == {
      "confidence": 0.70,
      "matchReason": "Belopp nära (±1%) och kundens telefonnummer matchar",
    }

  def test_keeps_the_name_reason_when_both_name_and_phone_match(self) -> None:
    score = calculate_match_score(swish_row(PAYER, description=f"{PAYER} {SWISH_ID} Swish Anna Exempel"), ANNA)
    assert score["confidence"] == 0.95
    assert "kundnamn matchar" in score["matchReason"]

  def test_never_matches_on_the_phone_alone(self) -> None:
    assert calculate_match_score(swish_row(PAYER, amount=900), ANNA)["confidence"] == 0

  def test_scores_on_the_amount_when_the_customer_has_no_phone(self) -> None:
    score = calculate_match_score(swish_row(PAYER), open_invoice("a", "F-2026101", "Anna Exempel", None))
    assert score == {"confidence": 0.80, "matchReason": "Exakt belopp (500 SEK)"}

  def test_scores_on_the_amount_when_the_row_carries_no_phone(self) -> None:
    score = calculate_match_score(swish_row(PAYER, description=f"Swish {SWISH_ID}"), ANNA)
    assert score == {"confidence": 0.80, "matchReason": "Exakt belopp (500 SEK)"}


class TestSwishPaymentAmongSameAmountInvoices:
  def test_picks_the_payers_invoice_over_another_customers_listed_first(self) -> None:
    pool: InvoiceMatchPool = {
      "invoices": [
        open_invoice("inv-other", "F-2026101", "Bertil Prov", "070-174 06 50"),
        open_invoice("inv-payer", "F-2026102", "Anna Exempel", "070-174 06 05"),
      ]
    }
    best = best_invoice_match(swish_row(PAYER), pool)
    assert best is not None
    assert (best["invoice"]["id"], best["confidence"]) == ("inv-payer", 0.95)
    matches = match_invoice_candidates(swish_row(PAYER), pool)["matches"]
    assert [(m["invoice"]["id"], m["confidence"]) for m in matches] == [("inv-payer", 0.95), ("inv-other", 0.80)]

  def test_leaves_the_order_unchanged_when_no_customer_has_a_phone(self) -> None:
    pool: InvoiceMatchPool = {
      "invoices": [open_invoice("inv-first", "F-2026101", "Bertil Prov", None), open_invoice("inv-second", "F-2026102", "Anna Exempel", None)]
    }
    matches = match_invoice_candidates(swish_row(PAYER), pool)["matches"]
    assert [(m["invoice"]["id"], m["confidence"]) for m in matches] == [("inv-first", 0.80), ("inv-second", 0.80)]

  def test_offers_nothing_when_the_phone_matches_but_the_amount_does_not(self) -> None:
    pool: InvoiceMatchPool = {"invoices": [open_invoice("inv-payer", "F-2026102", "Anna Exempel", "070-174 06 05")]}
    assert match_invoice_candidates(swish_row(PAYER, amount=900), pool)["matches"] == []
    assert best_invoice_match(swish_row(PAYER, amount=900), pool) is None
