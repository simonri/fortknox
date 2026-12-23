"""Port of src/lib/bookkeeping/__tests__/voucher-display-amount.test.ts (14 cases, the last one per shape): the "Belopp"
a verifikat shows in the list (crm#1280). A bank payment of an EU service read as the omslutning, about twice the money
that moved; the list shows the money line when the voucher records one movement through one money account, and the
omslutning otherwise.
"""

from decimal import Decimal
from typing import Any

import pytest
from api.bookkeeping.voucher_display_amount import VoucherDisplayAmount, voucher_display_amount
from api.tests.fixtures.voucher_display_amount_shapes import REVERSE_CHARGE_BANK_PAYMENT, VOUCHER_SHAPES, ShapeLine, VoucherShape


def entry(*lines: ShapeLine, source_type: str = "bank_transaction") -> dict[str, Any]:
  return {"source_type": source_type, "lines": [{"account_number": a, "debit_amount": d, "credit_amount": c} for a, d, c in lines]}


def money(amount: str, debit_total: str) -> VoucherDisplayAmount:
  return VoucherDisplayAmount(Decimal(amount), Decimal(debit_total), "money")


def total(amount: str) -> VoucherDisplayAmount:
  return VoucherDisplayAmount(Decimal(amount), Decimal(amount), "total")


class TestVoucherDisplayAmount:
  def test_shows_the_bank_amount_not_the_omslutning_for_a_reverse_charge_bank_payment(self) -> None:
    assert voucher_display_amount(entry(*REVERSE_CHARGE_BANK_PAYMENT)) == money("200", "450")

  def test_shows_the_same_amount_for_its_storno(self) -> None:
    assert voucher_display_amount(entry(*[(a, c, d) for a, d, c in REVERSE_CHARGE_BANK_PAYMENT], source_type="storno")) == money("200", "450")

  def test_a_plain_sale_paid_to_the_bank_shows_the_bank_amount_which_equals_the_omslutning(self) -> None:
    assert voucher_display_amount(entry(("1930", 1250, 0), ("3001", 0, 1000), ("2611", 0, 250))) == money("1250", "1250")

  def test_a_salary_payment_shows_the_net_pay_that_left_the_bank(self) -> None:
    salary = entry(("7010", 30000, 0), ("7510", 9426, 0), ("2710", 0, 7000), ("2731", 0, 9426), ("1930", 0, 23000), source_type="salary_payment")
    assert voucher_display_amount(salary) == money("23000", "39426")

  def test_a_card_payout_shows_the_net_that_reached_the_bank(self) -> None:
    assert voucher_display_amount(entry(("1930", 970, 0), ("6570", 30, 0), ("1580", 0, 1000))) == money("970", "1000")

  def test_a_manual_multi_line_voucher_without_a_bank_line_falls_back_to_the_omslutning(self) -> None:
    lines = (("2645", 50, 0), ("2614", 0, 50), ("6540", 200, 0), ("2440", 0, 200))
    assert voucher_display_amount(entry(*lines, source_type="manual")) == total("250")

  def test_a_voucher_with_two_19xx_lines_falls_back_to_the_omslutning(self) -> None:
    assert voucher_display_amount(entry(("1940", 5000, 0), ("1930", 0, 5000))) == total("5000")
    assert voucher_display_amount(entry(("1930", 600, 0), ("1910", 400, 0), ("3001", 0, 800), ("2611", 0, 200))) == total("1000")

  def test_a_split_settlement_falls_back(self) -> None:
    pos_day = entry(("1580", 9000, 0), ("1910", 1000, 0), ("3001", 0, 8000), ("2611", 0, 2000), source_type="manual")
    assert voucher_display_amount(pos_day) == total("10000")
    rot_cash_payment = entry(("1513", 5000, 0), ("1930", 5000, 0), ("3001", 0, 8000), ("2611", 0, 2000), source_type="invoice_cash_payment")
    assert voucher_display_amount(rot_cash_payment) == total("10000")
    partly_from_skattekonto = entry(("2710", 7000, 0), ("2731", 9000, 0), ("1630", 0, 4000), ("1930", 0, 12000), source_type="manual")
    assert voucher_display_amount(partly_from_skattekonto) == total("16000")

  def test_an_asset_on_the_opposite_side_does_not_make_it_a_split(self) -> None:
    assert voucher_display_amount(entry(("1630", 16000, 0), ("1930", 0, 16000))) == money("16000", "16000")

  def test_an_opening_balance_voucher_shows_the_omslutning_never_its_bank_balance(self) -> None:
    lines = (("1930", 40000, 0), ("1510", 10000, 0), ("2081", 0, 25000), ("2099", 0, 25000))
    assert voucher_display_amount(entry(*lines, source_type="opening_balance")) == total("50000")

  def test_treats_a_cash_account_kept_outside_19xx_as_a_money_account_when_it_is_passed_in(self) -> None:
    voucher = entry(("2645", 50, 0), ("2614", 0, 50), ("6540", 200, 0), ("1686", 0, 200))
    assert voucher_display_amount(voucher).basis == "total"
    assert voucher_display_amount(voucher, {"1686"}) == money("200", "250")

  def test_a_zero_money_line_falls_back_to_the_omslutning(self) -> None:
    assert voucher_display_amount(entry(("1930", 0, 0), ("2013", 300, 0), ("3305", 0, 300), source_type="correction")) == total("300")

  def test_accepts_numeric_strings_and_rounds_to_whole_ore(self) -> None:
    lines = (("2645", "0.1", "0"), ("2614", "0", "0.1"), ("6540", "0.2", "0"), ("1930", "0", "0.2"))
    assert voucher_display_amount(entry(*lines)) == money("0.2", "0.3")

  def test_an_entry_without_lines_shows_zero(self) -> None:
    assert voucher_display_amount({"source_type": "manual", "lines": []}) == total("0")
    assert voucher_display_amount({"source_type": "manual"}) == total("0")

  @pytest.mark.parametrize("shape", VOUCHER_SHAPES, ids=lambda shape: shape.name)
  def test_over_the_shapes_the_amount_sort_mirrors(self, shape: VoucherShape) -> None:
    """The SQL mirror (verifikat_list_rpc) is checked against the same shapes, so a rule change fails until both follow."""
    assert voucher_display_amount(entry(*shape.lines, source_type=shape.source_type), shape.extra_money_accounts) == shape.expected
