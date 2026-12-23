"""Port of src/lib/bookkeeping/__tests__/customer-receivable-lines.test.ts (10 cases)."""

from decimal import Decimal

import pytest
from api.bookkeeping.customer_receivable_lines import (
  CUSTOMER_RECEIVABLE_DEFAULT_ACCOUNT,
  CUSTOMER_RECEIVABLE_DEFAULT_DESCRIPTION,
  CUSTOMER_RECEIVABLE_DESCRIPTION_MAX,
  customer_receivable_lines,
  customer_receivable_total,
  is_customer_receivable_account,
)
from api.bookkeeping.payout_fee_lines import payout_bank_amount
from api.vat.moms_box_mapping import get_box_for_account


class TestIsCustomerReceivableAccount:
  def test_starts_on_1510_kundfordringar(self) -> None:
    assert CUSTOMER_RECEIVABLE_DEFAULT_ACCOUNT == "1510"

  def test_takes_the_151x_customer_receivable_accounts(self) -> None:
    assert all(map(is_customer_receivable_account, ["1510", "1511", "1512", "1513", "1518", "1519"]))

  def test_refuses_every_other_account_a_short_or_long_number_and_a_number_given_as_a_number(self) -> None:
    assert not any(map(is_customer_receivable_account, ["1930", "1520", "1500", "2440", "2420", "3740", "151", "15100", "", 1510]))

  @pytest.mark.needs_stub("api.vat.moms_box_mapping.get_box_for_account")
  def test_no_account_a_momsdeklaration_ruta_reads_can_take_a_receivable_row(self) -> None:
    receivables = [account for account in map(str, range(1000, 10000)) if is_customer_receivable_account(account)]
    assert receivables == [str(n) for n in range(1510, 1520)]
    assert get_box_for_account("2611") == "10"
    assert [account for account in receivables if get_box_for_account(account) is not None] == []


class TestCustomerReceivableLines:
  def test_rounds_to_the_ore_trims_the_text_and_falls_back_to_the_default_text(self) -> None:
    assert customer_receivable_lines(
      [
        {"account": "1510", "amount": Decimal("1250.004"), "description": "  Faktura 9001  "},
        {"account": "1510", "amount": Decimal("99.995")},
        {"account": "1510", "amount": 10, "description": "   "},
      ]
    ) == [
      {"account": "1510", "amount": 1250, "description": "Faktura 9001"},
      {"account": "1510", "amount": 100, "description": CUSTOMER_RECEIVABLE_DEFAULT_DESCRIPTION},
      {"account": "1510", "amount": 10, "description": CUSTOMER_RECEIVABLE_DEFAULT_DESCRIPTION},
    ]
    assert CUSTOMER_RECEIVABLE_DEFAULT_DESCRIPTION == "Kundfordran från tidigare bokföring"

  def test_cuts_a_long_text_to_the_line_length(self) -> None:
    [line] = customer_receivable_lines([{"account": "1510", "amount": 1, "description": "x" * 250}])
    assert len(line["description"]) == CUSTOMER_RECEIVABLE_DESCRIPTION_MAX

  def test_no_rows_none(self) -> None:
    assert customer_receivable_lines(None) == []
    assert customer_receivable_lines([]) == []


class TestCustomerReceivableTotalAndTheBankRow:
  def test_sums_the_rounded_rows_once(self) -> None:
    rows = [{"account": "1510", "amount": Decimal("0.1")}, {"account": "1510", "amount": Decimal("0.2")}]
    assert customer_receivable_total(rows) == Decimal("0.3")
    assert customer_receivable_total(None) == 0

  def test_a_deposit_is_the_invoices_less_the_fees_plus_the_receivable_from_before(self) -> None:
    assert payout_bank_amount("customer_invoice", 3000, 0, 1250) == 4250
    assert payout_bank_amount("customer_invoice", 3000, 25, 1250) == 4225

  def test_a_receivable_row_may_be_larger_than_the_invoices_it_is_paid_with(self) -> None:
    assert payout_bank_amount("customer_invoice", 100, 0, 9000) == 9100
