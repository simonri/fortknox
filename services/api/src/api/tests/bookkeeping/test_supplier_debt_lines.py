"""Port of src/lib/bookkeeping/__tests__/supplier-debt-lines.test.ts. The case that no account a momsdeklaration ruta reads
can take a debt row is tests/parity/bookkeeping/test_parity_bookkeeping_api15_part2.py's, over the recorded
VAT_ACCOUNT_TABLE (vat.api.01 ports the table)."""

from decimal import Decimal as D
from typing import Any

from api.bookkeeping.payout_fee_lines import payout_bank_amount
from api.bookkeeping.supplier_debt_lines import (
  SUPPLIER_DEBT_DEFAULT_ACCOUNT,
  SUPPLIER_DEBT_DEFAULT_DESCRIPTION,
  SUPPLIER_DEBT_DESCRIPTION_MAX,
  is_supplier_debt_account,
  supplier_debt_lines,
  supplier_debt_total,
)


class TestIsSupplierDebtAccount:
  def test_starts_on_2440_leverantorsskulder(self) -> None:
    assert SUPPLIER_DEBT_DEFAULT_ACCOUNT == "2440"

  def test_takes_the_244x_supplier_debt_accounts(self) -> None:
    assert all(is_supplier_debt_account(account) for account in ("2440", "2441", "2445", "2448", "2449"))

  def test_refuses_every_other_account_a_short_or_long_number_and_a_number_given_as_a_number(self) -> None:
    refused: list[Any] = ["1930", "2450", "2430", "2640", "6570", "244", "24400", "", 2440]
    assert [account for account in refused if is_supplier_debt_account(account)] == []


class TestSupplierDebtLines:
  def test_rounds_to_the_ore_trims_the_text_and_falls_back_to_the_default_text(self) -> None:
    debts = [
      {"account": "2440", "amount": D("12546.504"), "description": "  Faktura 4411 och 4412  "},
      {"account": "2448", "amount": D("99.995")},
      {"account": "2440", "amount": 10, "description": "   "},
      {"account": "2440", "amount": 1, "description": None},
    ]
    assert supplier_debt_lines(debts) == [
      {"account": "2440", "amount": D("12546.5"), "description": "Faktura 4411 och 4412"},
      {"account": "2448", "amount": D(100), "description": SUPPLIER_DEBT_DEFAULT_DESCRIPTION},
      {"account": "2440", "amount": D(10), "description": SUPPLIER_DEBT_DEFAULT_DESCRIPTION},
      {"account": "2440", "amount": D(1), "description": SUPPLIER_DEBT_DEFAULT_DESCRIPTION},
    ]

  def test_cuts_a_long_text_to_what_the_verifikat_line_keeps(self) -> None:
    [line] = supplier_debt_lines([{"account": "2440", "amount": 1, "description": "x" * 250}])
    assert len(line["description"]) == SUPPLIER_DEBT_DESCRIPTION_MAX

  def test_answers_no_rows_for_no_debts(self) -> None:
    assert supplier_debt_lines(None) == []
    assert supplier_debt_lines([]) == []


class TestSupplierDebtTotalAndTheBankRow:
  def test_sums_the_rounded_rows_once(self) -> None:
    assert supplier_debt_total([{"account": "2440", "amount": 0.1}, {"account": "2440", "amount": 0.2}]) == D("0.3")
    assert supplier_debt_total(None) == 0

  def test_a_supplier_payment_is_the_invoices_plus_the_fees_plus_the_debt_from_before(self) -> None:
    assert payout_bank_amount("supplier_invoice", 16000, 0, D("12546.5")) == D("28546.5")
    assert payout_bank_amount("supplier_invoice", 16000, 25, D("12546.5")) == D("28571.5")

  def test_a_debt_row_may_be_larger_than_the_invoices_it_is_paid_with(self) -> None:
    assert payout_bank_amount("supplier_invoice", 1000, 0, D("27546.5")) == D("28546.5")

  def test_a_customer_payout_counts_the_rows_from_before_as_receivables_it_also_pays(self) -> None:
    """A customer batch's rows from before are customer receivable rows (test_customer_receivable_lines): they add to
    the payout as well."""
    assert payout_bank_amount("customer_invoice", 10000, 1500, 500) == 9000
