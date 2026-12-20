"""Port of src/lib/bookkeeping/__tests__/template-bank-leg.test.ts (15 cases, and 2 for the branches they leave open).

crm#1321: a company's own mall applied to a bank transaction books the accounts it was saved with; only its bank line
moves to the transaction's settlement ledger.

A mall saved from a 1930 D / 1580 K payout had 1580 tagged "Betalning" (the derivation's equal-amount tie went to the
credit leg), and the bank dialog rewrote whatever line carried that tag to the bank account: the prefill came out
1930 D / 1930 K, which nets the bank to zero and which commit_journal_entry refuses (BANK_BOOKING_SETTLEMENT_CHANGED).
These tests compose exactly what TransactionBookingDialog prefills (apply_template, then template_bank_leg) and assert
what that guard checks.
"""

import math
from typing import Any

from api.bookkeeping.bank_leg import bank_side_of, template_bank_leg
from api.bookkeeping.template_library import apply_template
from api.common.js_number import js_parse_float
from api.money import round_ore_double


def line(account: str, side: str, type_: str, **extra: Any) -> dict[str, Any]:
  return {"account": account, "label": account, "side": side, "type": type_, "ratio": 1, **extra}


def prefill(lines: list[dict[str, Any]], transaction_amount: float, settlement_account: str) -> list[dict[str, Any]]:
  """What TransactionBookingDialog prefills: account and side per line."""
  form = apply_template(lines, abs(transaction_amount))
  bank_leg = template_bank_leg(lines, bank_side_of(transaction_amount), settlement_account)
  return [
    {**row, "account_number": settlement_account if bank_leg and i == bank_leg["index"] and bank_leg["moves"] else row["account_number"]}
    for i, row in enumerate(form)
  ]


def accounts(form: list[dict[str, Any]]) -> list[str]:
  return [f"{row['account_number']} {'D' if row['debit_amount'] else 'K'}" for row in form]


def _amount(raw: str) -> float:
  parsed = js_parse_float(raw)
  return 0.0 if math.isnan(parsed) else parsed


def bank_net(form: list[dict[str, Any]], settlement_account: str) -> float:
  """The bank net commit_journal_entry compares with the transaction amount."""
  net = 0.0
  for row in form:
    if row["account_number"] == settlement_account:
      net = net + _amount(row["debit_amount"]) - _amount(row["credit_amount"])
  return round_ore_double(net)


# The reported mall as it is stored: derived from 1930 D / 1580 K with the tie going to the credit leg.
PAYOUT = [line("1930", "debit", "business"), line("1580", "credit", "settlement")]


class TestTheMallBooksWhatWasSaved:
  def test_books_1930_d_1580_k_on_a_payout_into_1930_whatever_leg_is_tagged_betalning(self) -> None:
    form = prefill(PAYOUT, 1488, "1930")
    assert accounts(form) == ["1930 D", "1580 K"]
    assert bank_net(form, "1930") == 1488
    assert template_bank_leg(PAYOUT, "debit", "1930") == {"index": 0, "moves": False}

  def test_books_the_same_with_the_tags_the_right_way_round(self) -> None:
    tagged = [line("1930", "debit", "settlement"), line("1580", "credit", "business")]
    assert accounts(prefill(tagged, 1488, "1930")) == ["1930 D", "1580 K"]

  def test_moves_the_bank_line_never_the_receivable_for_a_payout_into_another_bank_account(self) -> None:
    form = prefill(PAYOUT, 1488, "1931")
    assert accounts(form) == ["1931 D", "1580 K"]
    assert bank_net(form, "1931") == 1488

  def test_never_rewrites_a_non_cash_line_of_a_mall_that_names_a_bank_on_any_line_tagged_betalning(self) -> None:
    # Saved from the default editor shape (debit Kostnad/Intäkt, credit Betalning) with a revenue account as the payment.
    revenue = [line("1930", "debit", "business"), line("3004", "credit", "settlement")]
    assert accounts(prefill(revenue, 1200, "1930")) == ["1930 D", "3004 K"]
    # A mall with every line tagged Betalning: only the bank stays a bank.
    all_tagged = [
      line("4010", "debit", "settlement", ratio=0.5),
      line("6570", "debit", "settlement", ratio=0.5),
      line("1930", "credit", "settlement"),
    ]
    form = prefill(all_tagged, -1000, "1930")
    assert accounts(form) == ["4010 D", "6570 D", "1930 K"]
    assert bank_net(form, "1930") == -1000


PURCHASE = [
  line("5410", "debit", "business", ratio=0.8),
  line("2641", "debit", "vat", vat_rate=0.25, ratio=None),
  line("1930", "credit", "settlement"),
]


class TestThe1930PlaceholderKeepsWorking:
  def test_moves_the_mall_bank_line_to_the_bank_the_purchase_was_paid_from(self) -> None:
    form = prefill(PURCHASE, -1000, "1932")
    assert accounts(form) == ["5410 D", "2641 D", "1932 K"]
    assert bank_net(form, "1932") == -1000

  def test_leaves_it_on_1930_when_the_purchase_was_paid_from_1930(self) -> None:
    assert template_bank_leg(PURCHASE, "credit", "1930") == {"index": 2, "moves": False}

  def test_moves_a_bank_line_the_old_editor_left_tagged_kostnad_intakt(self) -> None:
    untagged = [line("5420", "debit", "business"), line("1930", "credit", "business")]
    assert accounts(prefill(untagged, -250, "1931")) == ["5420 D", "1931 K"]

  def test_moves_a_19xx_line_to_a_cash_account_kept_outside_19xx(self) -> None:
    assert accounts(prefill(PURCHASE, -1000, "1686")) == ["5410 D", "2641 D", "1686 K"]


TO_SAVINGS = [line("1940", "debit", "business"), line("1930", "credit", "settlement")]


class TestTransfersBetweenOwnAccounts:
  def test_books_the_transfer_as_saved_from_its_1930_end(self) -> None:
    form = prefill(TO_SAVINGS, -5000, "1930")
    assert accounts(form) == ["1940 D", "1930 K"]
    assert bank_net(form, "1930") == -5000

  def test_books_the_transfer_as_saved_from_its_1940_end_instead_of_1940_against_itself(self) -> None:
    form = prefill(TO_SAVINGS, 5000, "1940")
    assert accounts(form) == ["1940 D", "1930 K"]
    assert bank_net(form, "1940") == 5000

  def test_moves_the_one_bank_line_on_the_bank_side_for_a_third_account(self) -> None:
    assert accounts(prefill(TO_SAVINGS, -5000, "1931")) == ["1940 D", "1931 K"]

  def test_moves_nothing_when_several_bank_lines_sit_on_the_bank_side(self) -> None:
    split = [
      line("6991", "debit", "business"),
      line("1930", "credit", "settlement", ratio=0.5),
      line("1910", "credit", "business", ratio=0.5),
    ]
    assert template_bank_leg(split, "credit", "1931") is None


# Saved for a purchase on credit or paid by the owner, then picked on a bank row: the line tagged Betalning is the only
# one that can say where the money moves, and as saved the bank would not move at all.
ON_ACCOUNT = [
  line("6230", "debit", "business", ratio=0.8),
  line("2640", "debit", "vat", vat_rate=0.25, ratio=None),
  line("2440", "credit", "settlement"),
]


class TestAMallWithoutABankLine:
  def test_moves_the_line_tagged_betalning_on_the_bank_side_to_the_bank(self) -> None:
    form = prefill(ON_ACCOUNT, -1000, "1930")
    assert accounts(form) == ["6230 D", "2640 D", "1930 K"]
    assert bank_net(form, "1930") == -1000

  def test_moves_nothing_when_the_tagged_line_is_not_on_the_bank_side(self) -> None:
    assert template_bank_leg(ON_ACCOUNT, "debit", "1930") is None

  def test_moves_nothing_when_several_lines_on_the_bank_side_are_tagged_betalning(self) -> None:
    two_tagged = [line("2710", "debit", "settlement"), line("2731", "debit", "business"), line("1630", "credit", "settlement")]
    assert template_bank_leg(two_tagged, "credit", "1930") == {"index": 2, "moves": True}
    assert template_bank_leg([*two_tagged, line("2510", "credit", "settlement")], "credit", "1930") is None


class TestNothingMovesWhenTheMallNamesItsBankOnTheOtherSideOnly:
  """Not in the TS: the two early exits of template_bank_leg that no case above reaches."""

  def test_a_mall_naming_the_settlement_ledger_on_its_other_side_is_prefilled_as_saved(self) -> None:
    assert template_bank_leg(TO_SAVINGS, "credit", "1940") is None
    assert accounts(prefill(TO_SAVINGS, -5000, "1940")) == ["1940 D", "1930 K"]

  def test_a_mall_naming_another_bank_on_its_other_side_never_moves_the_line_tagged_betalning(self) -> None:
    assert template_bank_leg(PAYOUT, "credit", "1931") is None
    assert accounts(prefill(PAYOUT, -1488, "1931")) == ["1930 D", "1580 K"]
