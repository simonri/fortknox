"""Port of src/lib/documents/bank-match/__tests__/facts.test.ts."""

from typing import Any

import pytest
from api.documents.bank_match.facts import LATE_PAYMENT_DAYS, BankMatchFacts, bank_match_facts, payment_window, search_range, window_due_date

_UNDEFINED = object()


def reading(fields: dict[str, Any]) -> dict[str, Any]:
  out = {name: {"value": value, "source": "vision", "evidence": "trolig"} for name, value in fields.items() if value is not _UNDEFINED}
  return {
    "document_id": "doc-1",
    "inbox_item_id": "item-1",
    "fields": out,
    "door": {"intake_source": "upload", "sender": None, "received_at": None},
    "notes": [],
  }


INVOICE: dict[str, Any] = {
  "document_type": "supplier_invoice",
  "seller_name": "Kontorsbolaget AB",
  "amount_due_for_payment": 1250,
  "invoice_currency_code": "sek",
  "remittance_information": "4711000123",
  "payment_account_bankgiro": "999-0003",
  "invoice_issue_date": "2026-09-01",
  "payment_due_date": "2026-09-30",
}


def facts_of(fields: dict[str, Any], arrived_on: str = "2026-09-02") -> BankMatchFacts:
  facts = bank_match_facts(reading(fields), None, arrived_on)
  assert facts is not None
  return facts


class TestBankMatchFacts:
  def test_reads_what_the_payment_should_look_like_off_the_one_reading(self) -> None:
    assert bank_match_facts(reading(INVOICE), None, "2026-09-02") == {
      "kind": "supplier_invoice",
      "direction": "out",
      "amount": 1250,
      "currency": "SEK",
      "reference": "4711000123",
      "bankgiro": "999-0003",
      "plusgiro": None,
      "supplier_bankgiro": None,
      "supplier_plusgiro": None,
      "iban": None,
      "issue_date": "2026-09-01",
      "due_date": "2026-09-30",
      "names": ["Kontorsbolaget AB"],
      "arrived_on": "2026-09-02",
    }

  def test_reads_the_iban_the_document_asks_to_be_paid_to(self) -> None:
    facts = facts_of({**INVOICE, "payment_account_iban": "SE45 5000 0000 0583 9825 7466"})
    assert facts.get("iban") == "SE45 5000 0000 0583 9825 7466"

  def test_a_credit_note_expects_money_back_its_amount_as_a_magnitude(self) -> None:
    facts = facts_of({**INVOICE, "document_type": "credit_note", "amount_due_for_payment": -500})
    assert (facts["kind"], facts["direction"], facts["amount"]) == ("credit_note", "in", 500)

  def test_a_receipt_below_zero_is_a_refund_a_receipt_has_no_due_date(self) -> None:
    facts = facts_of(
      {"document_type": "receipt", "amount_due_for_payment": -99, "invoice_issue_date": "2026-09-10", "payment_due_date": "2026-09-30"},
      "2026-09-11",
    )
    assert (facts["kind"], facts["direction"], facts["amount"], facts["due_date"], facts["currency"]) == ("receipt", "in", 99, None, "SEK")

  def test_adds_the_supplier_card_name_as_an_alias_and_its_giro_once_each(self) -> None:
    facts = bank_match_facts(reading(INVOICE), {"name": "kontorsbolaget ab", "bankgiro": "123-4566", "plusgiro": None}, "2026-09-02")
    assert facts is not None
    assert facts["names"] == ["Kontorsbolaget AB"]
    assert facts["supplier_bankgiro"] == "123-4566"
    aliased = bank_match_facts(reading(INVOICE), {"name": "KB Kontor Sverige", "bankgiro": None, "plusgiro": None}, "2026-09-02")
    assert aliased is not None
    assert aliased["names"] == ["Kontorsbolaget AB", "KB Kontor Sverige"]

  @pytest.mark.parametrize(
    "fields",
    [
      pytest.param({**INVOICE, "document_type": "government_letter"}, id="a government letter"),
      pytest.param({**INVOICE, "document_type": "other"}, id="another document"),
      pytest.param({**INVOICE, "document_type": _UNDEFINED}, id="no kind"),
      pytest.param({**INVOICE, "amount_due_for_payment": _UNDEFINED}, id="no amount"),
      pytest.param({**INVOICE, "amount_due_for_payment": 0}, id="a zero amount"),
      pytest.param({**INVOICE, "amount_due_for_payment": None}, id="an amount a person cleared"),
    ],
  )
  def test_matches_nothing_for(self, fields: dict[str, Any]) -> None:
    assert bank_match_facts(reading(fields), None, "2026-09-02") is None

  def test_drops_a_date_that_does_not_parse(self) -> None:
    assert facts_of({**INVOICE, "invoice_issue_date": "första september"})["issue_date"] is None


class TestPaymentWindow:
  def test_an_invoice_five_days_before_the_invoice_date_to_five_days_after_the_due_date(self) -> None:
    assert payment_window(facts_of(INVOICE)) == {
      "start": "2026-08-27",
      "end": "2026-10-05",
      "core_start": "2026-09-01",
      "core_end": "2026-09-30",
      "late_end": "2026-10-30",
    }

  def test_about_thirty_days_of_credit_on_the_side_that_is_missing(self) -> None:
    no_due = payment_window(facts_of({**INVOICE, "payment_due_date": _UNDEFINED}))
    assert no_due is not None
    assert (no_due["start"], no_due["end"]) == ("2026-08-27", "2026-10-06")
    no_issue = payment_window(facts_of({**INVOICE, "invoice_issue_date": _UNDEFINED}))
    assert no_issue is not None
    assert (no_issue["start"], no_issue["end"]) == ("2026-08-26", "2026-10-05")

  def test_a_late_payment_on_the_name_alone_one_more_credit_period_past_the_due_date(self) -> None:
    assert LATE_PAYMENT_DAYS == 30
    assert (payment_window(facts_of(INVOICE)) or {}).get("late_end") == "2026-10-30"
    assert (payment_window(facts_of({**INVOICE, "payment_due_date": _UNDEFINED})) or {}).get("late_end") == "2026-10-31"
    assert (payment_window(facts_of({**INVOICE, "invoice_issue_date": _UNDEFINED})) or {}).get("late_end") == "2026-10-30"

  def test_none_without_a_date_only_the_ocr_can_pair_it(self) -> None:
    assert payment_window(facts_of({**INVOICE, "invoice_issue_date": _UNDEFINED, "payment_due_date": _UNDEFINED})) is None

  def test_a_receipt_five_days_before_its_date_to_ten_after_never_late_the_matcher_handed_a_due_date_five_days_on(self) -> None:
    receipt = facts_of({"document_type": "receipt", "amount_due_for_payment": 99, "invoice_issue_date": "2026-09-10"}, "2026-09-11")
    assert payment_window(receipt) == {
      "start": "2026-09-05",
      "end": "2026-09-20",
      "core_start": "2026-09-10",
      "core_end": "2026-09-10",
      "late_end": "2026-09-20",
    }
    assert window_due_date(receipt) == "2026-09-15"

  def test_a_receipt_without_a_date_is_anchored_on_the_day_it_arrived(self) -> None:
    window = payment_window(facts_of({"document_type": "receipt", "amount_due_for_payment": 99}, "2026-09-11"))
    assert window is not None
    assert (window["start"], window["end"]) == ("2026-09-06", "2026-09-21")


class TestSearchRange:
  def test_spans_two_months_around_every_known_date_and_never_ends_before_today(self) -> None:
    facts = facts_of(INVOICE)
    assert search_range(facts, "2026-10-16") == {"from": "2026-07-03", "to": "2026-11-29"}
    assert search_range(facts, "2027-03-01") == {"from": "2026-07-03", "to": "2027-03-01"}
