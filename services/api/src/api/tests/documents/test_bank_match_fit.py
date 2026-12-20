"""Port of src/lib/documents/bank-match/__tests__/fit.test.ts.

The TS mocked lib/documents/reading/load; here api.documents.reading.load.load_document_reading is replaced the same
way (it is documents.api.05's stub until then)."""

import re
from decimal import Decimal
from typing import Any

import pytest
from api.documents.bank_match.facts import BankMatchFacts
from api.documents.bank_match.fit import document_fit_gate, document_row_mismatch, find_document_row_mismatch, format_mismatch_sv, is_mismatch_reason
from api.documents.reading import load as reading_load

SESSION: Any = object()
DASHES = re.compile("[–—]")


def facts(**overrides: Any) -> BankMatchFacts:
  base: dict[str, Any] = {
    "kind": "supplier_invoice",
    "direction": "out",
    "amount": 90,
    "currency": "EUR",
    "reference": None,
    "bankgiro": None,
    "plusgiro": None,
    "supplier_bankgiro": None,
    "supplier_plusgiro": None,
    "issue_date": "2026-10-01",
    "due_date": "2026-10-01",
    "names": ["Synthetic AI Ltd"],
    "arrived_on": "2026-10-26",
  }
  return {**base, **overrides}  # type: ignore[typeddict-item]


def row(**overrides: Any) -> dict[str, Any]:
  return {"amount": -202.78, "currency": "SEK", "description": "PODCASTTOOL", "original_description": "PODCASTTOOL", "date": "2026-10-23", **overrides}


class TestDocumentRowMismatch:
  def test_flags_a_document_from_another_seller_asking_for_more_than_the_row_paid_converted_through_kronor(self) -> None:
    # 90 EUR is about 1 030 kr: five times the 202.78 kr row, and the seller is not the one the bank names.
    assert document_row_mismatch(facts(), row(), 1029.6) == {
      "kind": "other_purchase",
      "document_direction": "out",
      "document_vendor": "Synthetic AI Ltd",
      "document_amount": 90,
      "document_currency": "EUR",
      "document_amount_sek": 1029.6,
      "transaction_text": "PODCASTTOOL",
      "transaction_amount": -202.78,
      "transaction_currency": "SEK",
    }

  def test_lets_the_same_seller_through_even_when_the_amount_is_larger_an_invoice_paid_in_parts(self) -> None:
    assert document_row_mismatch(facts(), row(description="SYNTHETIC AI LTD", original_description=None), 1029.6) is None

  def test_lets_a_smaller_document_through_whatever_the_seller_one_row_may_carry_several_documents(self) -> None:
    # Two 90 EUR invoices for one reimbursement of 2 059.64 kr.
    assert document_row_mismatch(facts(), row(amount=-2059.64, description="Utlägg", original_description="Utlägg"), 1029.6) is None

  def test_tolerates_a_card_rate_within_the_converted_amount_tolerance(self) -> None:
    assert document_row_mismatch(facts(amount=108, currency="SEK"), row(amount=-100), 108) is None
    assert document_row_mismatch(facts(amount=110, currency="SEK"), row(amount=-100), 110) is not None

  def test_compares_with_the_instructed_amount_when_the_row_was_paid_in_the_document_currency(self) -> None:
    paid_in_eur = row(instructed_amount=90, instructed_currency="EUR")
    assert document_row_mismatch(facts(), paid_in_eur, None) is None
    assert document_row_mismatch(facts(amount=180), paid_in_eur, None) is not None

  def test_has_no_verdict_without_a_rate_a_name_a_row_text_or_a_reading(self) -> None:
    assert document_row_mismatch(facts(), row(), None) is None
    assert document_row_mismatch(facts(names=[]), row(), 1029.6) is None
    assert document_row_mismatch(facts(), row(description=None, original_description="  ", merchant_name=None), 1029.6) is None
    assert document_row_mismatch(None, row(), 1029.6) is None

  def test_names_both_sides_in_swedish(self) -> None:
    mismatch = document_row_mismatch(facts(), row(), 1029.6)
    assert mismatch is not None
    text = format_mismatch_sv(mismatch)
    assert "Synthetic AI Ltd" in text
    assert "PODCASTTOOL" in text
    assert not DASHES.search(text)

  def test_takes_a_reason_of_a_few_words_never_a_bare_flag(self) -> None:
    assert is_mismatch_reason("Invoice paid in two parts") is True
    assert is_mismatch_reason("  ") is False
    assert is_mismatch_reason(True) is False


def receipt(**overrides: Any) -> BankMatchFacts:
  return facts(**{"kind": "receipt", "amount": 2390, "currency": "SEK", "names": ["Möbelvaruhuset"], "due_date": None, **overrides})


def named(**overrides: Any) -> dict[str, Any]:
  return row(**{"amount": 2390, "description": "MOBELVARUHUSET", "original_description": None, **overrides})


class TestDocumentRowMismatchDirection:
  def test_flags_a_purchase_receipt_on_money_that_came_in_though_the_amount_and_the_seller_agree(self) -> None:
    assert document_row_mismatch(receipt(), named(), 2390) == {
      "kind": "direction",
      "document_direction": "out",
      "document_vendor": "Möbelvaruhuset",
      "document_amount": 2390,
      "document_currency": "SEK",
      "document_amount_sek": None,
      "transaction_text": "MOBELVARUHUSET",
      "transaction_amount": 2390,
      "transaction_currency": "SEK",
    }

  def test_flags_a_refund_or_a_credit_note_on_money_that_went_out(self) -> None:
    refund = document_row_mismatch(receipt(direction="in"), named(amount=-2390), 2390)
    assert refund is not None
    assert (refund["kind"], refund["document_direction"]) == ("direction", "in")
    credit = document_row_mismatch(receipt(kind="credit_note", direction="in"), named(amount=-2390), 2390)
    assert credit is not None
    assert credit["kind"] == "direction"

  def test_needs_no_row_text_to_see_the_money_go_the_other_way(self) -> None:
    mismatch = document_row_mismatch(receipt(), named(description=None, merchant_name=None), 2390)
    assert mismatch is not None
    assert (mismatch["kind"], mismatch["transaction_text"]) == ("direction", None)

  def test_holds_a_document_that_names_no_seller_to_no_direction_it_may_be_the_companys_own_invoice(self) -> None:
    # The reading leaves the company itself out as seller: an own sales invoice paid by a customer.
    assert document_row_mismatch(facts(amount=2390, currency="SEK", names=[]), named(description="BG 5050-1055"), 2390) is None

  def test_lets_each_way_through_on_its_own_side(self) -> None:
    assert document_row_mismatch(receipt(), named(amount=-2390), 2390) is None
    assert document_row_mismatch(receipt(direction="in"), named(amount=2390), 2390) is None

  def test_says_in_swedish_which_way_each_side_went(self) -> None:
    purchase_on_refund_mismatch = document_row_mismatch(receipt(), named(), 2390)
    refund_on_purchase_mismatch = document_row_mismatch(receipt(direction="in"), named(amount=-2390), 2390)
    assert purchase_on_refund_mismatch is not None and refund_on_purchase_mismatch is not None
    purchase_on_refund = format_mismatch_sv(purchase_on_refund_mismatch)
    assert "Möbelvaruhuset" in purchase_on_refund
    assert "pengar in" in purchase_on_refund
    refund_on_purchase = format_mismatch_sv(refund_on_purchase_mismatch)
    assert "återbetalning" in refund_on_purchase
    assert "pengar ut" in refund_on_purchase
    assert not DASHES.search(f"{purchase_on_refund}{refund_on_purchase}")


READING = {
  "fields": {
    "document_type": {"value": "supplier_invoice"},
    "amount_due_for_payment": {"value": 90},
    "invoice_currency_code": {"value": "EUR"},
    "seller_name": {"value": "Synthetic AI Ltd"},
    "invoice_issue_date": {"value": "2026-10-01"},
  }
}


class Loader:
  def __init__(self, result: dict[str, Any] | Exception) -> None:
    self.result = result
    self.calls: list[tuple[Any, ...]] = []

  async def __call__(self, session: Any, company_id: Any, target: dict[str, Any]) -> dict[str, Any]:
    self.calls.append((session, company_id, target))
    if isinstance(self.result, Exception):
      raise self.result
    return self.result


class RateFor:
  def __init__(self, rate: Any = None) -> None:
    self.rate = rate
    self.calls: list[tuple[str, str]] = []

  async def __call__(self, currency: str, iso_date: str) -> Any:
    self.calls.append((currency, iso_date))
    return self.rate


@pytest.fixture
def loader(monkeypatch: pytest.MonkeyPatch) -> Loader:
  fake = Loader(READING)
  monkeypatch.setattr(reading_load, "load_document_reading", fake)
  return fake


@pytest.mark.asyncio
class TestFindDocumentRowMismatch:
  async def test_reads_the_document_converts_at_the_rate_for_its_date_and_decides(self, loader: Loader) -> None:
    rate_for = RateFor(11.44)
    mismatch = await find_document_row_mismatch(SESSION, "company-1", "doc-1", row(), rate_for=rate_for)
    assert loader.calls == [(SESSION, "company-1", {"documentId": "doc-1"})]
    assert rate_for.calls == [("EUR", "2026-10-01")]
    assert mismatch is not None
    assert (mismatch["document_amount_sek"], mismatch["transaction_text"]) == (Decimal("1029.60"), "PODCASTTOOL")

  async def test_never_raises_a_reading_that_fails_is_no_verdict(self, loader: Loader) -> None:
    loader.result = RuntimeError("read failed")
    assert await find_document_row_mismatch(SESSION, "company-1", "doc-1", row(), rate_for=RateFor()) is None

  async def test_has_no_verdict_for_a_document_the_bank_does_not_pay(self, loader: Loader) -> None:
    loader.result = {"fields": {**READING["fields"], "document_type": {"value": "other"}}}
    rate_for = RateFor()
    assert await find_document_row_mismatch(SESSION, "company-1", "doc-1", row(), rate_for=rate_for) is None
    assert rate_for.calls == []


@pytest.mark.asyncio
class TestDocumentFitGate:
  async def test_refuses_a_mismatch_with_no_stated_reason_naming_both_sides(self, loader: Loader) -> None:
    gate = document_fit_gate(SESSION, "company-1", None, rate_for=RateFor(11.44))
    refusal = await gate("doc-1", row())
    assert refusal is not None
    assert refusal["code"] == "DOC_ROW_MISMATCH"
    assert (refusal["details"]["document_vendor"], refusal["details"]["transaction_text"]) == ("Synthetic AI Ltd", "PODCASTTOOL")
    assert "Synthetic AI Ltd" in refusal["messageSv"]

  async def test_refuses_a_purchase_receipt_on_a_refund_unless_a_reason_is_stated(self, loader: Loader) -> None:
    loader.result = {
      "fields": {
        "document_type": {"value": "receipt"},
        "amount_due_for_payment": {"value": 2390},
        "invoice_currency_code": {"value": "SEK"},
        "seller_name": {"value": "Möbelvaruhuset"},
        "invoice_issue_date": {"value": "2026-10-02"},
      }
    }
    refund_row = row(amount=2390, description="MOBELVARUHUSET", original_description=None)
    refusal = await document_fit_gate(SESSION, "company-1", None)("doc-1", refund_row)
    assert refusal is not None
    assert refusal["code"] == "DOC_ROW_MISMATCH"
    assert (refusal["details"]["kind"], refusal["details"]["document_direction"]) == ("direction", "out")
    assert await document_fit_gate(SESSION, "company-1", "Shows what the refund was for")("doc-1", refund_row) is None

  async def test_lets_a_mismatch_through_with_a_stated_reason_and_a_fitting_document_without_one(self, loader: Loader) -> None:
    with_reason = document_fit_gate(SESSION, "company-1", "Invoice paid in two parts", rate_for=RateFor(11.44))
    assert await with_reason("doc-1", row()) is None
    fitting = document_fit_gate(SESSION, "company-1", None, rate_for=RateFor(11.44))
    assert await fitting("doc-1", row(amount=-2059.64, description="Utlägg", original_description=None)) is None
