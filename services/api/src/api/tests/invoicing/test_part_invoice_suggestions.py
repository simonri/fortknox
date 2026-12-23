"""Port of src/lib/invoices/__tests__/part-invoice-suggestions.test.ts (12): the invoice behind each part of a Bankgirot split."""

from collections.abc import Iterable
from typing import Any

import pytest
from api.invoices.part_invoice_suggestions import suggest_part_invoices
from api.tests.fixtures.bankgiro_parts import BOLAGET, KUND_AB, customer_invoice, part, supplier_invoice
from api.tests.port_manifest import behind_pin
from api.transactions.part_suggestions import BANKGIRO_SPLIT_CONFIDENCE, BANKGIRO_SPLIT_METHOD, split_is_complete

length_digit = behind_pin("files", "src/lib/invoices/ocr-keys.ts", "the length-digit OCR form")

# OCR references print the invoice number's digits plus a Luhn check digit: 1001 -> 10017, 1002 -> 10025, 1003 -> 10033.
INV_1001 = customer_invoice("inv-1001", "1001", 500, KUND_AB)
INV_1002 = customer_invoice("inv-1002", "1002", 1000, BOLAGET)
INV_1003 = customer_invoice("inv-1003", "1003", 250, KUND_AB, status="overdue")


def deposit(parts: list[dict[str, Any]], **overrides: Any) -> dict[str, Any]:
  return {
    "parentAmount": sum(p["amount"] for p in parts),
    "parts": parts,
    "customerInvoices": [INV_1001, INV_1002, INV_1003],
    "supplierInvoices": [],
    **overrides,
  }


def answers(suggestions: Iterable[Any]) -> list[tuple[str | None, str | None]]:
  return [(s["suggested_invoice_id"] or s["suggested_supplier_invoice_id"], s["suggestion_reason"]) for s in suggestions]


class TestDeposit:
  def test_resolves_three_parts_by_ocr_reference_by_the_listed_invoice_number_and_by_the_payers_one_open_invoice(self) -> None:
    parts = [
      part(amount=500, reference="10017", counterparty_name="Kund AB"),
      part(amount=1000, invoice_numbers=["1002"], counterparty_name="Bolaget i Norr AB"),
      part(amount=250, counterparty_org_number="5560160680", counterparty_name="KUND AB"),
    ]
    suggestions = suggest_part_invoices(deposit(parts))
    assert suggestions == [
      {"seq": 1, "suggested_invoice_id": "inv-1001", "suggested_supplier_invoice_id": None, "suggestion_reason": "ocr_exact"},
      {"seq": 2, "suggested_invoice_id": "inv-1002", "suggested_supplier_invoice_id": None, "suggestion_reason": "invoice_number"},
      {"seq": 3, "suggested_invoice_id": "inv-1003", "suggested_supplier_invoice_id": None, "suggestion_reason": "amount_only"},
    ]
    assert split_is_complete(1750, parts, suggestions)
    assert (BANKGIRO_SPLIT_METHOD, BANKGIRO_SPLIT_CONFIDENCE) == ("bankgiro_split", 0.95)

  def test_takes_the_bare_invoice_number_as_the_reference_too_and_a_reference_with_separators(self) -> None:
    parts = [part(amount=500, reference="1001"), part(amount=1000, reference="1 002")]
    assert answers(suggest_part_invoices(deposit(parts))) == [("inv-1001", "ocr_exact"), ("inv-1002", "ocr_exact")]

  @length_digit
  def test_reads_bankgirots_length_digit_ocr_and_never_one_whose_digits_do_not_fit(self) -> None:
    parts = [
      part(amount=500, reference="100164"),
      part(amount=1000, invoice_numbers=["100263"]),
      # 10015 + Luhn: a valid OCR whose length digit (5) is not its length (6).
      part(amount=250, reference="100156"),
      part(amount=250, reference="100360"),
    ]
    assert answers(suggest_part_invoices(deposit(parts))) == [("inv-1001", "ocr_exact"), ("inv-1002", "invoice_number"), (None, None), (None, None)]

  @length_digit
  def test_reads_the_length_digit_form_only_when_the_reference_names_no_invoice_the_older_ways(self) -> None:
    # 31658 is invoice 31658's own number and invoice 316's length-digit OCR.
    i316, i31658 = customer_invoice("inv-316", "316", 500, KUND_AB), customer_invoice("inv-31658", "31658", 500, BOLAGET)
    named = part(amount=500, reference="31658")
    assert answers(suggest_part_invoices(deposit([named], customerInvoices=[i316]))) == [("inv-316", "ocr_exact")]
    assert answers(suggest_part_invoices(deposit([named, named], customerInvoices=[i316, i31658]))) == [("inv-31658", "ocr_exact"), (None, None)]

  def test_accepts_a_partial_payment_only_when_the_payer_named_the_invoice_never_on_the_amount_alone(self) -> None:
    parts = [part(amount=300, reference="10017"), part(amount=600, invoice_numbers=["1002"]), part(amount=200, counterparty_name="Kund AB")]
    assert answers(suggest_part_invoices(deposit(parts))) == [("inv-1001", "ocr_exact"), ("inv-1002", "invoice_number"), (None, None)]
    # Above the remaining amount, a reference is not enough either.
    assert answers(suggest_part_invoices(deposit([part(amount=501, reference="10017")]))) == [(None, None)]

  def test_finds_nothing_for_an_unknown_reference_an_unknown_payer_or_a_payer_with_two_open_invoices_for_the_amount(self) -> None:
    twin = customer_invoice("inv-1004", "1004", 500, KUND_AB)
    parts = [part(reference="99999"), part(counterparty_name="Okänd AB"), part(counterparty_name="Kund AB")]
    suggestions = suggest_part_invoices(deposit(parts, customerInvoices=[INV_1001, INV_1002, twin]))
    assert answers(suggestions) == [(None, None)] * 3
    assert not split_is_complete(1500, parts, suggestions)

  def test_never_suggests_one_invoice_twice_a_claimed_one_one_in_another_currency_or_a_settled_one(self) -> None:
    eur = customer_invoice("inv-eur", "1005", 500, KUND_AB, currency="EUR")
    settled = customer_invoice("inv-paid", "1006", 500, KUND_AB, remaining_amount=0)
    parts = [part(amount=1000 if r == "10025" else 500, reference=r) for r in ("10017", "10017", "10025", "10058", "10066")]
    suggestions = suggest_part_invoices(deposit(parts, customerInvoices=[INV_1001, INV_1002, eur, settled], excludeInvoiceIds={"inv-1002"}))
    assert [s["suggested_invoice_id"] for s in suggestions] == ["inv-1001", None, None, None, None]

  @pytest.mark.parametrize(("amount", "parent"), [(500, 0), (-500, -500)])
  def test_leaves_every_part_unsuggested_on_a_zero_row_and_on_a_payout_against_customer_invoices(self, amount: int, parent: int) -> None:
    assert answers(suggest_part_invoices(deposit([part(amount=amount, reference="10017")], parentAmount=parent))) == [(None, None)]


class TestPayout:
  TELE = supplier_invoice(
    "si-tele",
    {"name": "Tele2 Sverige AB", "org_number": "5562673733", "bankgiro": "5020-3103", "plusgiro": None},
    1200,
    supplier_invoice_number="INV-2026-77",
    payment_reference="4711000000009",
  )
  ELBOLAGET = {"name": "Elbolaget AB", "org_number": "5590000001", "bankgiro": None, "plusgiro": "12 34 56-7"}
  EL = supplier_invoice("si-el", ELBOLAGET, 800, supplier_invoice_number="88012")
  EL_OTHER = supplier_invoice("si-el-2", ELBOLAGET, 300, supplier_invoice_number="88013")

  def suggest(self, parts: list[dict[str, Any]], *more: dict[str, Any]) -> list[Any]:
    return suggest_part_invoices(deposit(parts, customerInvoices=[], supplierInvoices=[self.TELE, self.EL, self.EL_OTHER, *more]))

  def test_resolves_two_parts_one_by_the_payment_reference_one_by_the_payees_plusgiro_and_the_amount(self) -> None:
    parts = [
      part(amount=-1200, reference="4711 0000 00009", counterparty_name="TELE2", counterparty_account="5020-3103"),
      part(amount=-800, counterparty_name="ELBOLAGET", counterparty_account="1234567"),
    ]
    suggestions = self.suggest(parts)
    assert answers(suggestions) == [("si-tele", "ocr_exact"), ("si-el", "amount_only")]
    assert [s["suggested_invoice_id"] for s in suggestions] == [None, None]
    assert split_is_complete(-2000, parts, suggestions)

  def test_takes_the_invoice_number_in_any_punctuation_the_invoices_own_payee_and_the_organisationsnummer(self) -> None:
    stated = supplier_invoice("si-stated", {"name": "X", "bankgiro": None, "org_number": None}, 150, payee_bankgiro="991-2345")
    parts = [
      part(amount=-800, invoice_numbers=["88 012"]),
      part(amount=-150, counterparty_account="9912345"),
      part(amount=-300, counterparty_org_number="5590000001"),
    ]
    assert answers(self.suggest(parts, stated)) == [("si-el", "invoice_number"), ("si-stated", "amount_only"), ("si-el-2", "amount_only")]

  def test_accepts_a_partial_payment_only_with_the_reference(self) -> None:
    parts = [
      part(amount=-700, reference="4711000000009"),
      part(amount=-700, counterparty_account="5020-3103"),
      part(amount=-42, counterparty_name="Elbolaget AB"),
    ]
    assert answers(self.suggest(parts)) == [("si-tele", "ocr_exact"), (None, None), (None, None)]


def test_a_split_is_complete_with_two_or_more_parts_every_part_suggested_summing_to_the_row_to_the_ore() -> None:
  def complete(amount: float, amounts: list[float], suggested: list[str | None]) -> bool:
    suggestions = [{"suggested_invoice_id": s, "suggested_supplier_invoice_id": None} for s in suggested]
    return split_is_complete(amount, [part(amount=a) for a in amounts], suggestions)

  assert complete(1500, [500, 1000], ["a", "b"])
  assert not complete(1500.01, [500, 1000], ["a", "b"])
  assert not complete(1500, [500, 1000], ["a", None])
  # One part is the single-invoice path, not a split.
  assert not complete(500, [500], ["a"])
  # Floating sums: 0.1 + 0.2 against 0.3.
  assert complete(0.3, [0.1, 0.2], ["a", "b"])
