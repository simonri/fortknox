"""Port of src/lib/bookkeeping/__tests__/payout-fee-lines.test.ts. The case that no account a
momsdeklaration ruta reads can take a fee is tests/parity/bookkeeping/test_parity_bookkeeping_api15.py's, over the recorded
VAT_ACCOUNT_TABLE (vat.api.01 ports the table)."""

from decimal import Decimal
from typing import Any

from api.bookkeeping.payout_fee_lines import (
  MAX_PAYOUT_FEES,
  PAYOUT_FEE_DEFAULT_DESCRIPTION,
  PAYOUT_FEE_DESCRIPTION_MAX,
  is_payout_fee_account,
  payout_bank_amount,
  payout_fee_lines,
  payout_fee_total,
  payout_fees_within_invoices,
)


class TestIsPayoutFeeAccount:
  def test_takes_the_class_6_fee_accounts_bank_card_and_factoring_fees(self) -> None:
    assert all(is_payout_fee_account(account) for account in ("6570", "6040", "6064", "6590"))

  def test_refuses_every_other_class_a_short_or_long_number_and_a_number_given_as_a_number(self) -> None:
    refused: list[Any] = ["1930", "3001", "4538", "5010", "7960", "8410", "657", "65700", "", 6570]
    assert [account for account in refused if is_payout_fee_account(account)] == []


class TestPayoutFeeLines:
  def test_rounds_to_the_ore_trims_the_text_and_falls_back_to_the_single_invoice_fee_text(self) -> None:
    fees = [
      {"account": "6570", "amount": 1500.004, "description": "  Stripe juni  "},
      {"account": "6040", "amount": 29.995},
      {"account": "6570", "amount": 10, "description": "   "},
      {"account": "6570", "amount": 1, "description": None},
    ]
    assert payout_fee_lines(fees) == [
      {"account": "6570", "amount": Decimal(1500), "description": "Stripe juni"},
      {"account": "6040", "amount": Decimal(30), "description": PAYOUT_FEE_DEFAULT_DESCRIPTION},
      {"account": "6570", "amount": Decimal(10), "description": PAYOUT_FEE_DEFAULT_DESCRIPTION},
      {"account": "6570", "amount": Decimal(1), "description": PAYOUT_FEE_DEFAULT_DESCRIPTION},
    ]

  def test_cuts_a_long_text_to_what_the_verifikat_line_keeps(self) -> None:
    [line] = payout_fee_lines([{"account": "6570", "amount": 1, "description": "x" * 250}])
    assert len(line["description"]) == PAYOUT_FEE_DESCRIPTION_MAX

  def test_answers_no_rows_for_no_fees(self) -> None:
    assert payout_fee_lines(None) == []
    assert payout_fee_lines([]) == []

  def test_caps_the_rows_at_five_as_the_schema_and_the_rpc_do(self) -> None:
    assert MAX_PAYOUT_FEES == 5


class TestPayoutFeeTotalAndPayoutBankAmount:
  def test_sums_the_rounded_rows_once(self) -> None:
    assert payout_fee_total([{"account": "6570", "amount": 0.1}, {"account": "6570", "amount": 0.2}]) == 0.3
    assert payout_fee_total(None) == 0

  def test_the_issues_example_invoices_of_6000_and_4000_less_a_1500_fee_are_a_payout_of_8500(self) -> None:
    assert payout_bank_amount("customer_invoice", 10000, 1500) == 8500

  def test_a_supplier_payment_is_the_invoices_plus_the_bank_fee(self) -> None:
    assert payout_bank_amount("supplier_invoice", 10000, 50) == 10050


class TestPayoutFeesWithinInvoices:
  def test_takes_an_ota_commission_of_18_percent_past_the_single_invoice_10_percent_cap(self) -> None:
    assert payout_fees_within_invoices(10000, 1800) is True

  def test_refuses_fees_as_large_as_the_invoices_or_larger(self) -> None:
    assert payout_fees_within_invoices(1000, 1000) is False
    assert payout_fees_within_invoices(1000, 1000.004) is False
    assert payout_fees_within_invoices(1000, 999.99) is True
