"""lib/bookkeeping/__tests__/invoice-cash-lines-header-rounding.test.ts: kontantmetoden, an invoice whose header total is
its rounded amount to pay while its rows carry the öre (an invoice imported from a provider that stores Att betala as
the total and folds the öresavrundning into the header net). The cash entry books the bank at what is owed, revenue and
moms at the rows, and the invoice's own öresavrundning on 3740, the way the source system booked it. Without that line
the entry did not balance and the engine refused it, so the invoice could be neither marked paid nor matched.

The header öresavrundning is invoice-lines.ts at f55bc8614 (bookkeeping.delta.21): those cases are behind the pin, the
cases the old-pin builder already passes run.
"""

from typing import Any

import pytest
from api.bookkeeping.invoice_lines import build_invoice_cash_lines
from api.money import to_double
from api.tests.bookkeeping.invoice_fakes import fake_invoice_owner_stubs
from api.tests.port_manifest import behind_pin

INVOICE_LINES_HEAD = behind_pin("files", "src/lib/bookkeeping/invoice-lines.ts", "buildInvoiceCashLines books the header's own öresavrundning on 3740")


@pytest.fixture(autouse=True)
def _owners(monkeypatch: pytest.MonkeyPatch) -> None:
  fake_invoice_owner_stubs(monkeypatch)


def item(**overrides: Any) -> dict[str, Any]:
  return {
    "id": "item-1",
    "invoice_id": "inv-1",
    "description": "Konsulttimmar",
    "quantity": 2.5,
    "unit": "h",
    "unit_price": 1250,
    "line_total": 3125,
    "vat_rate": 25,
    "vat_amount": 781.25,
    "sort_order": 1,
    "created_at": "2026-11-25",
    **overrides,
  }


def invoice(**overrides: Any) -> dict[str, Any]:
  """Rows: 3 125 + 5 000 = 8 125 net, 781,25 + 1 250 = 2 031,25 moms, together 10 156,25. Header: the rounded 10 156 to
  pay, the 0,25 folded into the net (8 124,75), the moms as the rows state it."""
  return {
    "id": "inv-1",
    "invoice_number": "2026-017",
    "total": 10156,
    "total_sek": 10156,
    "subtotal": 8124.75,
    "subtotal_sek": 8124.75,
    "vat_amount": 2031.25,
    "vat_amount_sek": 2031.25,
    "currency": "SEK",
    "exchange_rate": None,
    "vat_treatment": "standard_25",
    "items": [item(), item(id="item-2", quantity=4, line_total=5000, vat_amount=1250, sort_order=2)],
    **overrides,
  }


def rows(lines: list[dict[str, Any]]) -> list[list[Any]]:
  return [[line["account_number"], to_double(line["debit_amount"]), to_double(line["credit_amount"])] for line in lines]


def balances(lines: list[dict[str, Any]]) -> bool:
  debit = credit = 0.0
  for line in lines:
    debit = debit + to_double(line["debit_amount"])
    credit = credit + to_double(line["credit_amount"])
  return round((debit - credit) * 100) == 0 and debit > 0


def has_3740(lines: list[dict[str, Any]]) -> bool:
  return any(line["account_number"] == "3740" for line in lines)


class TestBuildInvoiceCashLinesOnAHeaderTotalRoundedToWholeKronor:
  @INVOICE_LINES_HEAD
  def test_marked_paid_1930_the_10156_owed_revenue_and_moms_the_rows_3740_debits_the_025(self) -> None:
    lines = build_invoice_cash_lines(invoice(), "aktiebolag", None, "1930")["lines"]
    assert rows(lines) == [["1930", 10156, 0], ["3001", 0, 8125], ["2611", 0, 2031.25], ["3740", 0.25, 0]]
    assert balances(lines)

  @INVOICE_LINES_HEAD
  def test_a_bank_payment_006_short_the_invoice_rounding_and_the_bank_gap_each_on_a_3740_line(self) -> None:
    lines = build_invoice_cash_lines(invoice(), "aktiebolag", None, "1930", 10155.94)["lines"]
    assert rows(lines) == [["1930", 10155.94, 0], ["3001", 0, 8125], ["2611", 0, 2031.25], ["3740", 0.25, 0], ["3740", 0.06, 0]]
    assert balances(lines)

  @INVOICE_LINES_HEAD
  def test_a_bank_payment_090_short_no_3740_line_reaches_a_krona(self) -> None:
    lines = build_invoice_cash_lines(invoice(), "aktiebolag", None, "1930", 10155.1)["lines"]
    assert rows(lines) == [["1930", 10155.1, 0], ["3001", 0, 8125], ["2611", 0, 2031.25], ["3740", 0.25, 0], ["3740", 0.9, 0]]
    assert balances(lines)

  @INVOICE_LINES_HEAD
  def test_a_header_rounded_up_rows_123456_total_1235_3740_credits_the_044(self) -> None:
    inv = invoice(
      total=1235,
      total_sek=1235,
      subtotal=988.09,
      subtotal_sek=988.09,
      vat_amount=246.91,
      vat_amount_sek=246.91,
      items=[item(quantity=1, unit_price=987.65, line_total=987.65, vat_amount=246.91)],
    )
    lines = build_invoice_cash_lines(inv, "aktiebolag", None, "1930")["lines"]
    assert rows(lines) == [["1930", 1235, 0], ["3001", 0, 987.65], ["2611", 0, 246.91], ["3740", 0, 0.44]]
    assert balances(lines)

  def test_a_gap_of_a_krona_or_more_is_never_rounding_no_3740_line(self) -> None:
    assert not has_3740(build_invoice_cash_lines(invoice(total=10155, total_sek=10155), "aktiebolag", None, "1930")["lines"])

  def test_a_header_that_is_not_its_rows_rounded_to_whole_kronor_no_3740_line(self) -> None:
    assert not has_3740(build_invoice_cash_lines(invoice(total=10156.1, total_sek=10156.1), "aktiebolag", None, "1930")["lines"])

  def test_a_header_whose_moms_differs_from_the_rows_is_not_rounding_of_the_amount_to_pay_no_3740_line(self) -> None:
    inv = invoice(subtotal=8125, subtotal_sek=8125, vat_amount=2031, vat_amount_sek=2031)
    assert not has_3740(build_invoice_cash_lines(inv, "aktiebolag", None, "1930")["lines"])

  def test_a_header_that_adds_up_to_its_rows_books_no_3740_line(self) -> None:
    inv = invoice(total=10156.25, total_sek=10156.25, subtotal=8125, subtotal_sek=8125)
    lines = build_invoice_cash_lines(inv, "aktiebolag", None, "1930")["lines"]
    assert rows(lines) == [["1930", 10156.25, 0], ["3001", 0, 8125], ["2611", 0, 2031.25]]
