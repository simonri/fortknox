"""Port of src/lib/documents/bank-match/__tests__/decide.test.ts.

The rules are the ones the callers bind, real, not mocked: invoicing's find_supplier_invoice_match and banking's giro
reading (api.transactions.giro_counterparty, a behaving stub until banking.api.18). The cases that reach the bank
feed's bankgiro pass through the row's counterparty giro (the payee giro on the invoice, the counterparty account or a
padded BG number in the bank text) need that pass as the pin has it (invoicing.delta.17): the Python matcher still
compares only the supplier card's giro against the description, so they wait for it.
"""

from typing import Any

import pytest
from api.documents.bank_match.decide import BankMatchRival, BankMatchRules, bank_row_claims, decide_bank_match
from api.documents.bank_match.facts import BankMatchFacts
from api.invoices.supplier_invoice_matching import find_supplier_invoice_match
from api.transactions.giro_counterparty import counterparty_giro_digits, giro_key

RULES = BankMatchRules(match_supplier_invoice=find_supplier_invoice_match, counterparty_giro_digits=counterparty_giro_digits, giro_key=giro_key)

# The bank feed's bankgiro pass at the pin reads the row's counterparty giro (counterpartyGiroDigits) against the
# invoice's payee giro too; the Python matcher is at the old pin until invoicing.delta.17 lands.
HEAD_GIRO_PASS = pytest.mark.needs_stub("api.invoices.supplier_invoice_matching.find_supplier_invoice_match (invoicing.delta.17)")


def invoice(**overrides: Any) -> BankMatchFacts:
  facts: dict[str, Any] = {
    "kind": "supplier_invoice",
    "direction": "out",
    "amount": 1250,
    "currency": "SEK",
    "reference": "4711000123",
    "bankgiro": "999-0003",
    "plusgiro": None,
    "supplier_bankgiro": None,
    "supplier_plusgiro": None,
    "issue_date": "2026-09-01",
    "due_date": "2026-09-30",
    "names": ["Kontorsbolaget AB"],
    "arrived_on": "2026-09-02",
  }
  return {**facts, **overrides}  # type: ignore[typeddict-item]


def row(**overrides: Any) -> dict[str, Any]:
  return {
    "id": "tx-1",
    "date": "2026-09-25",
    "amount": -1250,
    "currency": "SEK",
    "amount_sek": None,
    "exchange_rate": None,
    "description": "Betalning",
    "original_description": "Betalning",
    "merchant_name": None,
    "reference": None,
    "counterparty_account": None,
    **overrides,
  }


def decide(facts: BankMatchFacts, rows: list[dict[str, Any]], amount_sek: Any, rivals: list[BankMatchRival] | None = None) -> dict[str, Any] | None:
  return decide_bank_match(facts, rows, RULES, amount_sek, rivals or [])  # type: ignore[return-value]


def level(decision: dict[str, Any] | None) -> str | None:
  return decision["evidence_level"] if decision else None


def decision_of(transaction_id: str, basis: str, evidence_level: str) -> dict[str, str]:
  return {"transaction_id": transaction_id, "basis": basis, "evidence_level": evidence_level}


class TestExakt:
  def test_pairs_the_row_the_ocr_names_when_the_amount_agrees_outside_the_window_too(self) -> None:
    assert decide(invoice(), [row(reference="4711 0001 23", date="2026-12-15")], 1250) == decision_of("tx-1", "rule_ocr_reference", "exakt")

  def test_is_not_exakt_when_the_ocr_matches_but_the_amount_does_not(self) -> None:
    assert decide(invoice(), [row(reference="4711000123", amount=-1000)], 1250) is None

  def test_is_not_exakt_when_the_row_pays_another_giro_than_the_document_names(self) -> None:
    # No name on the row and another giro: nothing at all.
    assert decide(invoice(names=["Kontorsbolaget AB"]), [row(reference="4711000123", counterparty_account="5050-1055")], 1250) is None

  def test_a_row_that_carries_no_giro_does_not_contradict(self) -> None:
    assert level(decide(invoice(), [row(reference="4711000123")], 1250)) == "exakt"

  def test_a_payment_made_twice_under_one_ocr_proposes_the_first(self) -> None:
    rows = [row(id="tx-late", reference="4711000123", date="2026-09-28"), row(id="tx-early", reference="4711000123", date="2026-09-20")]
    assert (decide(invoice(), rows, 1250) or {}).get("transaction_id") == "tx-early"

  def test_outranks_a_stark_row(self) -> None:
    rows = [row(id="tx-giro", counterparty_account="999-0003"), row(id="tx-ocr", reference="4711000123")]
    assert decide(invoice(), rows, 1250) == decision_of("tx-ocr", "rule_ocr_reference", "exakt")


class TestStark:
  @HEAD_GIRO_PASS
  def test_pairs_the_row_whose_counterparty_giro_is_the_one_the_document_names(self) -> None:
    assert decide(invoice(reference=None), [row(counterparty_account="999-0003")], 1250) == decision_of("tx-1", "rule_counterparty", "stark")

  @HEAD_GIRO_PASS
  def test_reads_the_supplier_card_giro_as_the_bank_feed_does(self) -> None:
    facts = invoice(reference=None, bankgiro=None, supplier_bankgiro="999-0003")
    assert level(decide(facts, [row(description="BG 999-0003", original_description="BG 999-0003")], 1250)) == "stark"

  @HEAD_GIRO_PASS
  def test_never_before_the_payment_window(self) -> None:
    assert decide(invoice(reference=None), [row(counterparty_account="999-0003", date="2026-08-02")], 1250) is None
    assert decide(invoice(reference=None), [row(counterparty_account="999-0003", date="2026-08-26")], 1250) is None
    assert level(decide(invoice(reference=None), [row(counterparty_account="999-0003", date="2026-08-27")], 1250)) == "stark"


# Due 2026-09-30; the window ends five days after, 2026-10-05.
NO_OCR = invoice(reference=None)
BY_NAME = invoice(reference=None, bankgiro=None)


def giro_row(**overrides: Any) -> dict[str, Any]:
  """As an internet bank prints a giro payment: the payee, its padded bankgiro, the payment kind."""
  return row(
    description="KONTORSBOLAGET BG 0000009990003",
    original_description="KONTORSBOLAGET BG 0000009990003 Bg-bet. via internet",
    **overrides,
  )


class TestLatePayment:
  @HEAD_GIRO_PASS
  def test_the_amount_and_the_payee_giro_after_the_due_date_stark_the_basis_the_giro(self) -> None:
    assert decide(NO_OCR, [giro_row(date="2026-10-12")], 1250) == decision_of("tx-1", "rule_counterparty", "stark")

  @HEAD_GIRO_PASS
  def test_the_giro_needs_no_end(self) -> None:
    assert level(decide(NO_OCR, [giro_row(date="2026-12-20")], 1250)) == "stark"

  def test_the_giro_still_has_to_agree_to_the_ore(self) -> None:
    assert decide(NO_OCR, [giro_row(date="2026-10-12", amount=-1250.5)], 1250) is None

  def test_the_amount_and_the_name_alone_within_thirty_days_of_the_due_date_trolig(self) -> None:
    assert decide(BY_NAME, [row(date="2026-10-20", merchant_name="KONTORSBOLAGET")], 1250) == decision_of("tx-1", "rule_amount_date", "trolig")
    assert level(decide(BY_NAME, [row(date="2026-10-30", merchant_name="KONTORSBOLAGET")], 1250)) == "trolig"

  def test_too_late_on_the_name_alone_nothing(self) -> None:
    assert decide(BY_NAME, [row(date="2026-10-31", merchant_name="KONTORSBOLAGET")], 1250) is None
    assert decide(BY_NAME, [row(date="2026-12-01", merchant_name="KONTORSBOLAGET")], 1250) is None

  def test_late_on_the_name_alone_needs_the_amount_to_the_ore_and_no_other_payees_giro_on_the_row(self) -> None:
    assert decide(BY_NAME, [row(date="2026-10-20", amount=-1251, merchant_name="KONTORSBOLAGET")], 1250) is None
    # The document names its giro; the row pays another one.
    other_giro = row(date="2026-10-20", description="KONTORSBOLAGET BG 5050-1055", original_description=None)
    assert decide(NO_OCR, [other_giro], 1250) is None
    # Inside the window the same row stays what it was: the name and the window agree.
    assert level(decide(NO_OCR, [{**other_giro, "date": "2026-09-25"}], 1250)) == "trolig"

  def test_never_on_the_amount_and_a_late_date_alone(self) -> None:
    assert decide(BY_NAME, [row(date="2026-10-12", merchant_name="IKEA")], 1250) is None

  def test_without_a_due_date_the_thirty_days_of_credit_the_window_assumes_come_first(self) -> None:
    undated = invoice(reference=None, bankgiro=None, due_date=None)
    assert level(decide(undated, [row(date="2026-10-31", merchant_name="KONTORSBOLAGET")], 1250)) == "trolig"
    assert decide(undated, [row(date="2026-11-01", merchant_name="KONTORSBOLAGET")], 1250) is None

  def test_a_row_inside_the_window_outranks_a_late_one_at_the_same_level(self) -> None:
    rows = [giro_row(id="late", date="2026-10-15"), giro_row(id="on-time", date="2026-09-28")]
    assert (decide(NO_OCR, rows, 1250) or {}).get("transaction_id") == "on-time"

  @HEAD_GIRO_PASS
  def test_the_levels_come_first_a_late_giro_outranks_a_name_inside_the_window(self) -> None:
    rows = [row(id="name", date="2026-09-25", merchant_name="KONTORSBOLAGET"), giro_row(id="giro", date="2026-10-15")]
    assert (decide(NO_OCR, rows, 1250) or {}).get("transaction_id") == "giro"

  def test_late_rows_are_ranked_by_how_late_they_are_and_a_tie_proposes_nothing(self) -> None:
    rows = [giro_row(id="later", date="2026-10-22"), giro_row(id="late", date="2026-10-12")]
    assert (decide(NO_OCR, rows, 1250) or {}).get("transaction_id") == "late"
    assert decide(NO_OCR, [giro_row(id="a", date="2026-10-12"), giro_row(id="b", date="2026-10-12")], 1250) is None

  @HEAD_GIRO_PASS
  def test_a_receipt_is_never_late_whatever_agrees(self) -> None:
    receipt = invoice(kind="receipt", reference=None, issue_date="2026-09-10", due_date=None)
    assert level(decide(receipt, [giro_row(date="2026-09-19")], 1250)) == "stark"
    assert decide(receipt, [giro_row(date="2026-09-21")], 1250) is None

  def test_a_late_row_naming_another_card_is_another_payment(self) -> None:
    other_card = row(date="2026-10-12", merchant_name="KONTORSBOLAGET", description="KONTORSBOLAGET K1234")
    assert decide({**BY_NAME, "card_last4": "3667"}, [other_card], 1250) is None


# A made-up Swedbank account: clearing 81234, account 123 456 789-0, inside the IBAN's last seventeen digits.
BY_ACCOUNT = invoice(reference=None, bankgiro=None, iban="SE78 8000 0812 3412 3456 7890")


def transfer(**overrides: Any) -> dict[str, Any]:
  return row(**{"description": "Överföring", "original_description": "Överföring", "reference": "812341234567890", **overrides})


class TestPayeeBankAccount:
  def test_the_rows_reference_is_the_clearing_and_account_number_inside_the_iban_stark_like_a_giro(self) -> None:
    assert decide(BY_ACCOUNT, [transfer()], 1250) == decision_of("tx-1", "rule_counterparty", "stark")

  def test_in_the_counterparty_account_too_spaced_or_hyphenated_and_late_like_a_giro(self) -> None:
    assert level(decide(BY_ACCOUNT, [transfer(reference=None, counterparty_account="81234-123 456 789-0")], 1250)) == "stark"
    assert (decide(BY_ACCOUNT, [transfer(date="2026-11-20")], 1250) or {}).get("basis") == "rule_counterparty"

  def test_a_bank_whose_iban_carries_the_clearing_with_a_four_digit_one(self) -> None:
    seb = invoice(reference=None, bankgiro=None, iban="SE45 5000 0000 0583 9825 7466")
    assert level(decide(seb, [transfer(reference="5839 8257466")], 1250)) == "stark"

  def test_never_on_part_of_the_number_another_account_text_around_it_another_amount_or_a_foreign_iban(self) -> None:
    assert decide(BY_ACCOUNT, [transfer(reference="1234567890")], 1250) is None
    assert decide(BY_ACCOUNT, [transfer(reference="812341234567891")], 1250) is None
    assert decide(BY_ACCOUNT, [transfer(reference="Faktura 812341234567890")], 1250) is None
    assert decide(BY_ACCOUNT, [transfer(amount=-1200)], 1250) is None
    assert decide({**BY_ACCOUNT, "iban": "DE89 3704 0044 0532 0130 00"}, [transfer(reference="370400440532013000")], 1250) is None

  def test_an_iban_whose_account_part_is_too_short_to_hold_a_clearing_never_agrees(self) -> None:
    short = invoice(reference=None, bankgiro=None, iban="SE21 6000 0000 0001 2345 6789")
    assert decide(short, [transfer(reference="123456789")], 1250) is None


# The same amount to the same giro every month: September's and October's invoices.
SEPTEMBER = invoice(reference=None, issue_date="2026-09-01", due_date="2026-09-30")
OCTOBER = invoice(reference=None, issue_date="2026-10-01", due_date="2026-10-31", arrived_on="2026-10-02")


def rival(facts: BankMatchFacts) -> BankMatchRival:
  return {"facts": facts, "amount_sek": facts["amount"]}


def giro_account_row(**overrides: Any) -> dict[str, Any]:
  return row(**{"counterparty_account": "999-0003", **overrides})


class TestRivals:
  @HEAD_GIRO_PASS
  def test_a_row_inside_this_months_window_is_never_last_months_late(self) -> None:
    on_time = [giro_account_row(date="2026-10-25")]
    assert decide(SEPTEMBER, on_time, 1250, [rival(OCTOBER)]) is None
    assert decide(OCTOBER, on_time, 1250, [rival(SEPTEMBER)]) == decision_of("tx-1", "rule_counterparty", "stark")

  @HEAD_GIRO_PASS
  def test_without_this_months_item_in_the_inbox_last_months_late_claim_stands(self) -> None:
    assert level(decide(SEPTEMBER, [giro_account_row(date="2026-10-25")], 1250, [])) == "stark"

  @HEAD_GIRO_PASS
  def test_each_month_keeps_its_own_row_when_both_are_there(self) -> None:
    rows = [giro_account_row(id="sep-paid", date="2026-09-24"), giro_account_row(id="oct-paid", date="2026-10-26")]
    assert (decide(SEPTEMBER, rows, 1250, [rival(OCTOBER)]) or {}).get("transaction_id") == "sep-paid"
    assert (decide(OCTOBER, rows, 1250, [rival(SEPTEMBER)]) or {}).get("transaction_id") == "oct-paid"

  @HEAD_GIRO_PASS
  def test_two_open_items_the_same_amount_one_late_row_the_nearer_item_gets_it(self) -> None:
    first = invoice(reference=None, issue_date="2026-09-01", due_date="2026-09-30")
    second = invoice(reference=None, issue_date="2026-09-08", due_date="2026-10-07")
    late = [giro_account_row(date="2026-10-20")]
    assert decide(first, late, 1250, [rival(second)]) is None
    assert (decide(second, late, 1250, [rival(first)]) or {}).get("transaction_id") == "tx-1"

  def test_two_open_items_as_late_as_each_other_neither_gets_the_row(self) -> None:
    twin = invoice(reference=None, issue_date="2026-09-02", due_date="2026-09-30")
    late = [giro_account_row(date="2026-10-20")]
    assert decide(SEPTEMBER, late, 1250, [rival(twin)]) is None
    assert decide(twin, late, 1250, [rival(SEPTEMBER)]) is None

  @HEAD_GIRO_PASS
  def test_a_rival_the_row_fits_at_a_higher_level_takes_it_however_late(self) -> None:
    # This item knows only the name; the rival knows the giro too.
    by_name = invoice(reference=None, bankgiro=None, issue_date="2026-09-08", due_date="2026-10-07")
    late = [giro_account_row(date="2026-10-20", merchant_name="KONTORSBOLAGET")]
    assert level(decide(by_name, late, 1250)) == "trolig"
    assert decide(by_name, late, 1250, [rival(SEPTEMBER)]) is None
    assert level(decide(SEPTEMBER, late, 1250, [rival(by_name)])) == "stark"

  def test_a_rival_holding_the_row_inside_its_window_takes_it_whatever_its_level(self) -> None:
    october_by_name = invoice(reference=None, bankgiro=None, issue_date="2026-10-01", due_date="2026-10-31")
    rows = [giro_account_row(date="2026-10-25", merchant_name="KONTORSBOLAGET")]
    assert decide(SEPTEMBER, rows, 1250, [rival(october_by_name)]) is None
    assert level(decide(october_by_name, rows, 1250, [rival(SEPTEMBER)])) == "trolig"

  def test_a_rival_whose_ocr_names_the_row_takes_it(self) -> None:
    named = invoice(reference="5550001", issue_date="2026-09-15", due_date="2026-10-15")
    rows = [giro_account_row(date="2026-10-25", reference="5550001")]
    assert decide(SEPTEMBER, rows, 1250, [rival(named)]) is None

  @HEAD_GIRO_PASS
  def test_a_rival_the_row_does_not_fit_changes_nothing(self) -> None:
    other = invoice(reference=None, bankgiro="5050-1055", names=["Annan Leverantör AB"], issue_date="2026-10-01", due_date="2026-10-31")
    pricier = invoice(reference=None, amount=1300, issue_date="2026-10-01", due_date="2026-10-31")
    late = [giro_account_row(date="2026-10-25")]
    assert level(decide(SEPTEMBER, late, 1250, [rival(other), rival(pricier)])) == "stark"

  @HEAD_GIRO_PASS
  def test_a_rival_whose_money_goes_the_other_way_never_holds_the_row(self) -> None:
    # October's credit note from the same supplier and giro: money that comes back, never this payment out.
    credit_note = invoice(kind="credit_note", direction="in", reference=None, issue_date="2026-10-01", due_date="2026-10-31")
    late = [giro_account_row(date="2026-10-25")]
    assert level(decide(SEPTEMBER, late, 1250, [rival(credit_note)])) == "stark"

  @HEAD_GIRO_PASS
  def test_a_claim_inside_the_window_is_decided_as_it_always_was(self) -> None:
    # Two open invoices the same row pays inside both windows: neither is late, both propose it.
    same_week = invoice(reference=None, issue_date="2026-09-03", due_date="2026-10-02")
    rows = [giro_account_row(date="2026-09-25")]
    assert (decide(SEPTEMBER, rows, 1250, [rival(same_week)]) or {}).get("transaction_id") == "tx-1"


class TestMoneyDirection:
  PURCHASE = invoice(kind="receipt", reference=None, bankgiro=None, amount=2390, issue_date="2026-10-02", due_date=None, names=["Möbelvaruhuset"])
  REFUND = {**PURCHASE, "direction": "in"}

  @staticmethod
  def named(**overrides: Any) -> dict[str, Any]:
    return row(**{"date": "2026-10-02", "merchant_name": "MOBELVARUHUSET", **overrides})

  def test_a_purchase_receipt_is_never_paid_by_money_that_came_in_whatever_else_agrees(self) -> None:
    assert decide(self.PURCHASE, [self.named(amount=2390)], 2390) is None
    assert level(decide(self.PURCHASE, [self.named(amount=-2390)], 2390)) == "trolig"

  def test_a_refund_is_never_the_money_that_went_out_for_the_purchase(self) -> None:
    assert decide(self.REFUND, [self.named(amount=-2390)], 2390) is None  # type: ignore[arg-type]
    assert level(decide(self.REFUND, [self.named(amount=2390)], 2390)) == "trolig"  # type: ignore[arg-type]


class TestBankRowClaims:
  @HEAD_GIRO_PASS
  def test_every_row_the_item_could_be_paid_by_and_the_late_claims_whose_rivals_must_be_read(self) -> None:
    claims = bank_row_claims(NO_OCR, [giro_account_row(id="late", date="2026-10-20"), row(id="other", merchant_name="IKEA")], RULES, 1250)
    assert [r["id"] for r in claims["claimable"]] == ["late"]
    assert [r["id"] for r in claims["contested"]] == ["late"]

  @HEAD_GIRO_PASS
  def test_no_rival_is_needed_when_a_claim_inside_the_window_outranks_every_late_one(self) -> None:
    claims = bank_row_claims(NO_OCR, [giro_account_row(id="late", date="2026-10-20"), giro_account_row(id="on-time", date="2026-09-28")], RULES, 1250)
    assert sorted(r["id"] for r in claims["claimable"]) == ["late", "on-time"]
    assert claims["contested"] == []

  @HEAD_GIRO_PASS
  def test_a_late_claim_at_a_higher_level_than_the_one_inside_the_window_is_contested(self) -> None:
    rows = [giro_account_row(id="late", date="2026-10-20"), row(id="name", date="2026-09-28", merchant_name="KONTORSBOLAGET")]
    assert [r["id"] for r in bank_row_claims(NO_OCR, rows, RULES, 1250)["contested"]] == ["late"]


class TestTrolig:
  def test_pairs_the_row_that_names_the_seller(self) -> None:
    assert decide(BY_NAME, [row(merchant_name="KONTORSBOLAGET")], 1250) == decision_of("tx-1", "rule_amount_date", "trolig")

  def test_accepts_the_supplier_card_name_as_an_alias(self) -> None:
    rows = [row(description="TELENOR")]
    as_read = invoice(reference=None, bankgiro=None, names=["Bredbandsbolaget i Sverige AB"])
    assert decide(as_read, rows, 1250) is None
    with_card = invoice(reference=None, bankgiro=None, names=["Bredbandsbolaget i Sverige AB", "Telenor Sverige AB"])
    assert level(decide(with_card, rows, 1250)) == "trolig"

  def test_never_on_amount_and_date_alone(self) -> None:
    assert decide(BY_NAME, [row(merchant_name="IKEA")], 1250) is None

  def test_never_a_near_name_telia_is_not_tele2(self) -> None:
    assert decide(invoice(reference=None, bankgiro=None, names=["Telia"]), [row(merchant_name="Tele2")], 1250) is None

  def test_a_tie_the_date_cannot_break_proposes_nothing(self) -> None:
    rows = [row(id="a", date="2026-09-10", merchant_name="Kontorsbolaget"), row(id="b", date="2026-09-20", merchant_name="Kontorsbolaget")]
    assert decide(BY_NAME, rows, 1250) is None

  def test_the_row_inside_the_issue_to_due_span_wins_over_one_after_it(self) -> None:
    rows = [row(id="late", date="2026-10-03", merchant_name="Kontorsbolaget"), row(id="due", date="2026-09-29", merchant_name="Kontorsbolaget")]
    assert (decide(BY_NAME, rows, 1250) or {}).get("transaction_id") == "due"

  def test_a_receipt_paid_the_day_it_is_dated_settled_up_to_ten_days_later(self) -> None:
    receipt = invoice(kind="receipt", reference=None, bankgiro=None, issue_date="2026-09-10", due_date=None, names=["Clas Ohlson"])
    assert level(decide(receipt, [row(date="2026-09-17", merchant_name="CLAS OHLSON 123")], 1250)) == "trolig"
    assert decide(receipt, [row(date="2026-09-22", merchant_name="CLAS OHLSON 123")], 1250) is None

  def test_a_credit_note_compares_the_refund_the_same_way(self) -> None:
    credit = invoice(kind="credit_note", direction="in", reference=None, bankgiro=None)
    assert level(decide(credit, [row(amount=1250, merchant_name="Kontorsbolaget")], 1250)) == "trolig"


USD = invoice(kind="receipt", currency="USD", amount=20, reference=None, bankgiro=None, issue_date="2026-09-10", due_date=None, names=["OpenAI, LLC"])


class TestAnotherCurrency:
  def test_compares_through_kronor_within_the_receipt_matchers_converted_tolerance_and_says_trolig(self) -> None:
    assert decide(USD, [row(date="2026-09-11", amount=-215, merchant_name="OPENAI")], 210) == decision_of("tx-1", "rule_amount_date", "trolig")

  def test_refuses_a_kronor_amount_too_far_from_the_rate(self) -> None:
    assert decide(USD, [row(date="2026-09-11", amount=-250, merchant_name="OPENAI")], 210) is None

  def test_never_without_a_rate_20_usd_is_not_20_kr(self) -> None:
    assert decide(USD, [row(date="2026-09-11", amount=-20, merchant_name="OPENAI")], None) is None

  def test_a_row_in_the_documents_own_currency_compares_raw(self) -> None:
    decision = decide(USD, [row(date="2026-09-11", amount=-20, currency="USD", amount_sek=-212, merchant_name="OPENAI")], 210)
    assert level(decision) == "trolig"


# The X subscription (a real case): invoice J0LVRPBD-0003 from "X Internet Unlimited Company", 83 kr, due 2026-10-03;
# its receipt from the same mail says card 3667; the bank row reads "X CORP. PAID FEATURES K3667": the card network's
# brand, not the seller's name.
X = invoice(
  amount=83, reference=None, bankgiro=None, issue_date="2026-10-03", due_date="2026-10-03", names=["X Internet Unlimited Company"], arrived_on="2026-10-03"
)
# The same purchase once the supplier card carries the bank's name for it (an alias).
X_WITH_ALIAS: BankMatchFacts = {**X, "names": ["X Internet Unlimited Company", "X Corp."]}


def x_row(**overrides: Any) -> dict[str, Any]:
  return row(**{"date": "2026-10-05", "amount": -83, "description": "X CORP. PAID FEATURES K3667", "original_description": None, **overrides})


def with_card(facts: BankMatchFacts, card: str) -> BankMatchFacts:
  return {**facts, "card_last4": card}


class TestCard:
  def test_the_real_names_do_not_agree_with_the_bank_text_without_the_card_nothing_is_proposed(self) -> None:
    assert decide(X, [x_row()], 83) is None

  def test_the_row_naming_the_same_card_the_same_amount_to_the_ore_and_inside_the_window_trolig_without_the_name(self) -> None:
    assert decide(with_card(X, "3667"), [x_row()], 83) == decision_of("tx-1", "rule_amount_date", "trolig")

  def test_never_above_trolig_without_the_name_whatever_else_agrees(self) -> None:
    assert level(decide(with_card(X, "3667"), [x_row()], 83)) == "trolig"

  def test_the_same_card_and_amount_outside_the_payment_window_is_no_proposal(self) -> None:
    assert decide(with_card(X, "3667"), [x_row(date="2026-11-20")], 83) is None
    assert decide(with_card(X, "3667"), [x_row(date="2026-09-20")], 83) is None

  def test_the_same_card_with_another_amount_is_no_proposal(self) -> None:
    assert decide(with_card(X, "3667"), [x_row(amount=-84)], 83) is None
    assert decide(with_card(X, "3667"), [x_row(amount=-83.5)], 83) is None

  def test_a_row_naming_another_card_is_another_payment_alias_or_not(self) -> None:
    assert decide(with_card(X, "1234"), [x_row()], 83) is None
    assert decide(with_card(X_WITH_ALIAS, "1234"), [x_row()], 83) is None

  def test_a_row_naming_no_card_neither_strengthens_nor_stands_in_for_the_name(self) -> None:
    assert decide(with_card(X, "3667"), [x_row(description="X CORP. PAID FEATURES")], 83) is None
    assert level(decide(with_card(X_WITH_ALIAS, "3667"), [x_row(description="X CORP. PAID FEATURES")], 83)) == "trolig"

  def test_with_the_name_as_well_amount_name_window_and_card_say_stark_on_the_same_basis(self) -> None:
    assert decide(X_WITH_ALIAS, [x_row()], 83) == decision_of("tx-1", "rule_amount_date", "trolig")
    assert decide(with_card(X_WITH_ALIAS, "3667"), [x_row()], 83) == decision_of("tx-1", "rule_amount_date", "stark")

  def test_the_card_picks_the_right_row_of_two_the_date_cannot_tell_apart(self) -> None:
    rows = [x_row(id="other-card", description="X CORP. PAID FEATURES K1234"), x_row(id="this-card")]
    assert decide(X_WITH_ALIAS, rows, 83) is None
    assert decide(with_card(X_WITH_ALIAS, "3667"), rows, 83) == decision_of("this-card", "rule_amount_date", "stark")
    # Without the name the card still picks it, at trolig.
    assert decide(with_card(X, "3667"), rows, 83) == decision_of("this-card", "rule_amount_date", "trolig")

  def test_two_rows_naming_the_same_card_and_amount_the_date_cannot_tell_apart_propose_nothing(self) -> None:
    assert decide(with_card(X, "3667"), [x_row(id="first"), x_row(id="second")], 83) is None

  def test_a_converted_amount_stays_trolig_with_the_card(self) -> None:
    usd = with_card(USD, "3667")
    decision = decide(usd, [row(date="2026-09-11", amount=-215, merchant_name="OPENAI", description="OPENAI K3667")], 210)
    assert level(decision) == "trolig"

  def test_a_converted_amount_never_gets_a_proposal_from_the_card_alone(self) -> None:
    usd = with_card(USD, "3667")
    assert decide(usd, [row(date="2026-09-11", amount=-215, description="CHATGPT SUBSCR K3667")], 210) is None

  def test_an_ocr_match_stays_exakt_whatever_card_the_row_names(self) -> None:
    decision = decide(with_card(invoice(), "1234"), [row(reference="4711000123", description="Betalning K9999")], 1250)
    assert level(decision) == "exakt"
