"""Port of src/lib/bookkeeping/__tests__/payment-fee.test.ts: the rule for a payment provider's fee withheld from a
customer payment (crm#1364), shared by the match plan and both payment builders.

overpayment.ts has no test of its own in Accounted; its rule is pinned here the same way, and both run through the
payment builders in tests/parity/bookkeeping/test_parity_invoice_lines.py."""

from decimal import Decimal

import pytest
from api.bookkeeping.overpayment import CUSTOMER_ADVANCE_ACCOUNT, is_overpayment_account, overpayment_allowed, overpayment_excess, overpayment_line
from api.bookkeeping.payment_fee import PAYMENT_FEE_ACCOUNT, is_payment_fee_account, payment_fee_allowed, payment_fee_line, payment_fee_shortfall


class TestPaymentFeeAccount:
  def test_is_the_payment_fees_role_6570_bankkostnader_in_the_se_pack(self) -> None:
    assert PAYMENT_FEE_ACCOUNT == "6570"


class TestPaymentFeeShortfall:
  def test_is_what_the_bank_moved_short_of_what_was_owed_from_a_krona_up(self) -> None:
    assert payment_fee_shortfall(34429.04, 33773.05) == Decimal("655.99")
    assert payment_fee_shortfall(100, 99) == 1

  def test_is_0_for_an_exact_overpaid_or_ore_rounded_settlement(self) -> None:
    assert payment_fee_shortfall(100, 100) == 0
    assert payment_fee_shortfall(100, 120) == 0
    assert payment_fee_shortfall(812.4, 812) == 0


class TestPaymentFeeAllowed:
  def test_takes_a_fee_on_6570_strictly_under_a_tenth_of_what_was_owed(self) -> None:
    assert payment_fee_allowed("6570", 655.99, 34429.04) is True
    assert payment_fee_allowed("6570", 999.99, 10000) is True
    assert payment_fee_allowed("6570", 1000, 10000) is False

  def test_refuses_any_other_account_and_a_non_positive_fee(self) -> None:
    assert payment_fee_allowed("6064", 10, 1000) is False
    assert payment_fee_allowed("6570", 0, 1000) is False
    assert is_payment_fee_account(PAYMENT_FEE_ACCOUNT) is True
    assert is_payment_fee_account(6570) is False


class TestPaymentFeeLine:
  def test_debits_the_fee_account_with_no_vat_line_beside_it(self) -> None:
    assert payment_fee_line(Decimal("655.99"), "6570") == {
      "account_number": "6570",
      "debit_amount": Decimal("655.99"),
      "credit_amount": 0,
      "line_description": "Avgift betaltjänst",
    }


class TestOverpayment:
  def test_the_excess_starts_where_the_ore_band_ends(self) -> None:
    assert overpayment_excess(1000, 1049.5) == Decimal("49.5")
    assert overpayment_excess(1000, 1000) == 0
    assert overpayment_excess(1000, 990) == 0

  @pytest.mark.parametrize(
    ("account", "excess", "allowed"), [("2420", 500, True), ("3740", 9.99, True), ("3740", 10, False), ("2420", 0, True), ("3960", 5, False)]
  )
  def test_2420_takes_any_excess_and_3740_one_under_10_kr(self, account: str, excess: float, allowed: bool) -> None:
    assert overpayment_allowed(account, excess) is allowed

  def test_only_the_two_accounts_are_overpayment_accounts(self) -> None:
    assert is_overpayment_account(CUSTOMER_ADVANCE_ACCOUNT) is True
    assert is_overpayment_account("3740") is True
    assert is_overpayment_account(2420) is False

  def test_the_line_credits_the_account(self) -> None:
    line = overpayment_line(Decimal("49.5"), "2420")
    assert (line["account_number"], line["debit_amount"], line["credit_amount"]) == ("2420", 0, Decimal("49.5"))
