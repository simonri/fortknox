"""lib/bookkeeping/__tests__/supplier-payment-lines.test.ts: the SEK clearing of a supplier payment, the one
öresavrundning rule both accounting methods share, the kontantmetoden settlement and the bank-fee line. Purchasing's
supplierInvoiceDisplayFigures is faked with its TS body while it is a PortStub."""

from decimal import Decimal
from typing import Any

import pytest
from api.bookkeeping.supplier_payment_lines import (
  add_supplier_bank_fee_line,
  build_supplier_payment_clearing_lines,
  resolve_supplier_cash_settlement,
  supplier_ore_residual,
  supplier_ore_rounding_line,
)
from api.money import sum_ore
from api.tests.bookkeeping.supplier_fakes import fake_supplier_owner_stubs


@pytest.fixture(autouse=True)
def _owners(monkeypatch: pytest.MonkeyPatch) -> None:
  fake_supplier_owner_stubs(monkeypatch)


def sum_debit(lines: list[dict[str, Any]]) -> Decimal:
  return sum_ore(line["debit_amount"] for line in lines)


def sum_credit(lines: list[dict[str, Any]]) -> Decimal:
  return sum_ore(line["credit_amount"] for line in lines)


def line(lines: list[dict[str, Any]], account: str) -> dict[str, Any] | None:
  return next((row for row in lines if row["account_number"] == account), None)


def get(lines: list[dict[str, Any]], account: str) -> dict[str, Any]:
  found = line(lines, account)
  assert found is not None, account
  return found


def settle(invoice: dict[str, Any], owed: Any, known: Any = None) -> dict[str, Decimal]:
  return resolve_supplier_cash_settlement(invoice=invoice, owed_sek=owed, known_bank_sek=known)


# buildSupplierPaymentClearingLines


def test_books_the_ore_residual_to_3740_credit_when_the_bank_paid_a_sub_krona_less() -> None:
  built = build_supplier_payment_clearing_lines(ap_sek=11231.25, bank_sek=11231, payment_account="1930")
  lines = built["lines"]
  assert built["oreDiffSek"] == Decimal("0.25")
  assert get(lines, "2440")["debit_amount"] == Decimal("11231.25")
  assert get(lines, "1930")["credit_amount"] == 11231
  assert get(lines, "3740")["credit_amount"] == Decimal("0.25")
  assert get(lines, "3740")["debit_amount"] == 0
  assert sum_debit(lines) == sum_credit(lines)


def test_books_the_ore_residual_to_3740_debit_when_the_bank_paid_a_sub_krona_more() -> None:
  built = build_supplier_payment_clearing_lines(ap_sek=11231, bank_sek=11231.25, payment_account="1930")
  lines = built["lines"]
  assert built["oreDiffSek"] == Decimal("-0.25")
  assert get(lines, "2440")["debit_amount"] == 11231
  assert get(lines, "1930")["credit_amount"] == Decimal("11231.25")
  assert get(lines, "3740")["debit_amount"] == Decimal("0.25")
  assert sum_debit(lines) == sum_credit(lines)


def test_emits_no_3740_line_for_an_exact_settlement() -> None:
  built = build_supplier_payment_clearing_lines(ap_sek=2390, bank_sek=2390, payment_account="1930")
  lines = built["lines"]
  assert built["oreDiffSek"] == 0
  assert len(lines) == 2
  assert line(lines, "3740") is None
  assert get(lines, "2440")["debit_amount"] == 2390
  assert get(lines, "1930")["credit_amount"] == 2390


def test_treats_a_krona_or_more_shortfall_as_a_genuine_partial() -> None:
  built = build_supplier_payment_clearing_lines(ap_sek=11231.25, bank_sek=5000, payment_account="1930")
  lines = built["lines"]
  assert built["oreDiffSek"] == 0
  assert len(lines) == 2
  assert line(lines, "3740") is None
  assert get(lines, "2440")["debit_amount"] == 5000
  assert get(lines, "1930")["credit_amount"] == 5000


def test_honours_the_1_kr_band_boundary() -> None:
  absorbed = build_supplier_payment_clearing_lines(ap_sek=1000.99, bank_sek=1000, payment_account="1930")
  assert absorbed["oreDiffSek"] == Decimal("0.99")
  assert get(absorbed["lines"], "3740")["credit_amount"] == Decimal("0.99")

  not_absorbed = build_supplier_payment_clearing_lines(ap_sek=1001, bank_sek=1000, payment_account="1930")
  assert not_absorbed["oreDiffSek"] == 0
  assert line(not_absorbed["lines"], "3740") is None
  assert get(not_absorbed["lines"], "2440")["debit_amount"] == 1000


def test_credits_the_chosen_payment_account_not_a_hardcoded_1930() -> None:
  lines = build_supplier_payment_clearing_lines(ap_sek=500, bank_sek=500, payment_account="1932")["lines"]
  assert get(lines, "1932")["credit_amount"] == 500
  assert line(lines, "1930") is None


# supplierOreResidual (#2852)


def test_residual_is_owed_minus_bank_when_the_difference_is_sub_krona() -> None:
  assert supplier_ore_residual(1234.44, 1234) == Decimal("0.44")
  assert supplier_ore_residual(1234.56, 1235) == Decimal("-0.44")


def test_residual_is_0_for_an_exact_settlement_and_for_a_krona_or_more() -> None:
  assert supplier_ore_residual(1234.56, 1234.56) == 0
  assert supplier_ore_residual(1001, 1000) == 0
  assert supplier_ore_residual(1000, 1001) == 0
  assert supplier_ore_residual(1000.99, 1000) == Decimal("0.99")


def test_residual_never_reports_float_drift() -> None:
  assert supplier_ore_residual(0.1 + 0.2, 0.3) == 0


# supplierOreRoundingLine


def test_rounding_line_credits_3740_for_vinst_and_debits_it_for_forlust() -> None:
  assert supplier_ore_rounding_line(0.44) == {
    "account_number": "3740",
    "debit_amount": 0,
    "credit_amount": Decimal("0.44"),
    "line_description": "Öresavrundning",
  }
  assert supplier_ore_rounding_line(-0.44) == {
    "account_number": "3740",
    "debit_amount": Decimal("0.44"),
    "credit_amount": 0,
    "line_description": "Öresavrundning",
  }


# resolveSupplierCashSettlement

ROUNDED = {"total": 1234.56, "currency": "SEK", "ore_rounding": True}


def test_no_bank_row_settles_at_the_whole_krona_amount_when_the_invoice_rounds() -> None:
  assert settle(ROUNDED, 1234.56) == {"bankSek": 1235, "oreDiffSek": Decimal("-0.44")}
  assert settle({"total": 1234.44, "currency": "SEK", "ore_rounding": True}, 1234.44) == {"bankSek": 1234, "oreDiffSek": Decimal("0.44")}


def test_no_bank_row_stays_exact_when_the_flag_is_off_the_total_whole_or_the_currency_foreign() -> None:
  for invoice in (
    {"total": 1234.56, "currency": "SEK", "ore_rounding": False},
    {"total": 1234.56, "currency": "SEK", "ore_rounding": None},
    {"total": 1234.56, "currency": "SEK"},
  ):
    assert settle(invoice, 1234.56) == {"bankSek": Decimal("1234.56"), "oreDiffSek": 0}
  assert settle({"total": 1235, "currency": "SEK", "ore_rounding": True}, 1235) == {"bankSek": 1235, "oreDiffSek": 0}
  assert settle({"total": 100.5, "currency": "EUR", "ore_rounding": True}, 1105.5) == {"bankSek": Decimal("1105.5"), "oreDiffSek": 0}


def test_bank_row_known_decides_whatever_the_flag_says() -> None:
  assert settle({"total": 1234.56, "currency": "SEK", "ore_rounding": False}, 1234.56, 1235) == {"bankSek": 1235, "oreDiffSek": Decimal("-0.44")}
  assert settle(ROUNDED, 1234.56, 1234.56) == {"bankSek": Decimal("1234.56"), "oreDiffSek": 0}
  assert settle(ROUNDED, 1234.56, 1234) == {"bankSek": 1234, "oreDiffSek": Decimal("0.56")}


def test_bank_row_a_krona_or_more_off_books_the_exact_debt() -> None:
  assert settle(ROUNDED, 1234.56, 1300) == {"bankSek": Decimal("1234.56"), "oreDiffSek": 0}


def test_never_rounds_a_zero_or_negative_net() -> None:
  assert settle({"total": -10.5, "currency": "SEK", "ore_rounding": True}, -10.5) == {"bankSek": Decimal("-10.5"), "oreDiffSek": 0}


# addSupplierBankFeeLine


def test_fee_grows_the_payment_account_credit_and_debits_6570() -> None:
  lines = build_supplier_payment_clearing_lines(ap_sek=1000, bank_sek=1000, payment_account="1930", bank_fee_sek=12.5)["lines"]
  assert get(lines, "2440")["debit_amount"] == 1000
  assert get(lines, "1930")["credit_amount"] == Decimal("1012.5")
  assert get(lines, "6570")["debit_amount"] == Decimal("12.5")
  assert get(lines, "6570")["credit_amount"] == 0
  assert sum_debit(lines) == sum_credit(lines)


def test_fee_stacks_on_an_oresavrundning_settlement_without_touching_3740() -> None:
  lines = build_supplier_payment_clearing_lines(ap_sek=11231.25, bank_sek=11231, payment_account="1930", bank_fee_sek=5)["lines"]
  assert get(lines, "3740")["credit_amount"] == Decimal("0.25")
  assert get(lines, "1930")["credit_amount"] == 11236
  assert sum_debit(lines) == sum_credit(lines)


def test_fee_is_a_no_op_for_a_zero_or_missing_fee() -> None:
  lines: list[dict[str, Any]] = [
    {"account_number": "2440", "debit_amount": 100, "credit_amount": 0},
    {"account_number": "1930", "debit_amount": 0, "credit_amount": 100},
  ]
  add_supplier_bank_fee_line(lines, "1930", 0)
  add_supplier_bank_fee_line(lines, "1930", None)
  assert len(lines) == 2


def test_fee_tags_the_lines_it_adds_with_the_payment_bag_one_copy_per_line() -> None:
  bag = {"6": "P1"}
  lines: list[dict[str, Any]] = [{"account_number": "2440", "debit_amount": 100, "credit_amount": 0, "dimensions": dict(bag)}]
  add_supplier_bank_fee_line(lines, "1930", 10, bag)
  assert [[row["account_number"], row["dimensions"]] for row in lines] == [["2440", bag], ["1930", bag], ["6570", bag]]
  assert lines[1]["dimensions"] is not lines[2]["dimensions"]
  assert lines[2]["dimensions"] is not bag


def test_fee_adds_untagged_lines_without_a_bag() -> None:
  lines: list[dict[str, Any]] = [
    {"account_number": "2440", "debit_amount": 100, "credit_amount": 0},
    {"account_number": "1930", "debit_amount": 0, "credit_amount": 100},
  ]
  add_supplier_bank_fee_line(lines, "1930", 10)
  assert lines[2] == {"account_number": "6570", "debit_amount": 10, "credit_amount": 0, "line_description": "Bankavgift"}
  assert "dimensions" not in lines[2]
