"""lib/bookkeeping/__tests__/invoice-cash-lines-ore.test.ts: the kontantmetoden entry matched to a bank row books 1930
at what arrived and the sub-krona gap to the customer share on 3740; revenue and moms stay on the invoice amounts."""

from decimal import Decimal as D
from typing import Any

import pytest
from api.bookkeeping.invoice_entries import create_invoice_cash_entry
from api.bookkeeping.invoice_lines import build_invoice_cash_lines, invoice_cash_bank_sek
from api.money import to_double
from api.tests.bookkeeping.invoice_fakes import Captured, fake_invoice_owner_stubs


@pytest.fixture(autouse=True)
def _owners(monkeypatch: pytest.MonkeyPatch) -> None:
  fake_invoice_owner_stubs(monkeypatch)


def item(**overrides: Any) -> dict[str, Any]:
  return {
    "id": "item-1",
    "invoice_id": "inv-1",
    "description": "Konsulttjänst",
    "quantity": 1,
    "unit": "st",
    "unit_price": 987.65,
    "line_total": 987.65,
    "vat_rate": 25,
    "vat_amount": 246.91,
    "sort_order": 0,
    **overrides,
  }


def invoice(**overrides: Any) -> dict[str, Any]:
  """987,65 + 246,91 moms = 1 234,56."""
  return {
    "id": "inv-1",
    "invoice_number": "2026-042",
    "total": 1234.56,
    "total_sek": None,
    "subtotal": 987.65,
    "subtotal_sek": None,
    "vat_amount": 246.91,
    "vat_amount_sek": None,
    "currency": "SEK",
    "exchange_rate": None,
    "vat_treatment": "standard_25",
    "items": [item()],
    **overrides,
  }


def rows(lines: list[dict[str, Any]]) -> list[list[Any]]:
  return [[line["account_number"], line["debit_amount"], line["credit_amount"]] for line in lines]


def balances(lines: list[dict[str, Any]]) -> bool:
  debit = credit = 0.0
  for line in lines:
    debit = debit + to_double(line["debit_amount"])
    credit = credit + to_double(line["credit_amount"])
  return round((debit - credit) * 100) == 0 and debit > 0


class TestBuildInvoiceCashLinesWithAKnownBankAmount:
  def test_paid_over_1930_takes_the_bank_3740_credits_the_044(self) -> None:
    lines = build_invoice_cash_lines(invoice(), "aktiebolag", None, "1930", 1235)["lines"]
    assert rows(lines) == [["1930", 1235, 0], ["3001", 0, D("987.65")], ["2611", 0, D("246.91")], ["3740", 0, D("0.44")]]
    assert balances(lines)

  def test_paid_short_1930_takes_the_bank_3740_debits_the_056(self) -> None:
    lines = build_invoice_cash_lines(invoice(), "aktiebolag", None, "1930", 1234)["lines"]
    assert rows(lines) == [["1930", 1234, 0], ["3001", 0, D("987.65")], ["2611", 0, D("246.91")], ["3740", D("0.56"), 0]]
    assert balances(lines)

  def test_exact_payment_is_the_entry_without_a_bank_amount(self) -> None:
    exact = build_invoice_cash_lines(invoice(), "aktiebolag", None, "1930", 1234.56)
    assert exact["lines"] == build_invoice_cash_lines(invoice(), "aktiebolag")["lines"]
    assert not any(line["account_number"] == "3740" for line in exact["lines"])

  def test_a_gap_of_a_krona_or_more_is_never_rounding(self) -> None:
    before = build_invoice_cash_lines(invoice(), "aktiebolag")["lines"]
    assert build_invoice_cash_lines(invoice(), "aktiebolag", None, "1930", 1233.56)["lines"] == before
    assert build_invoice_cash_lines(invoice(), "aktiebolag", None, "1930", 1236)["lines"] == before

  def test_a_foreign_invoice_ignores_the_bank_amount(self) -> None:
    eur = invoice(currency="EUR", exchange_rate=11.5, total=125, subtotal=100, vat_amount=25, items=[item(unit_price=100, line_total=100, vat_amount=25)])
    before = build_invoice_cash_lines(eur, "aktiebolag")["lines"]
    assert build_invoice_cash_lines(eur, "aktiebolag", None, "1930", 1437)["lines"] == before

  def test_rot_the_customer_share_is_what_is_owed(self) -> None:
    rot = invoice(
      total=1252.5,
      subtotal=1002,
      vat_amount=250.5,
      deduction_total=375.75,
      items=[item(unit_price=1002, line_total=1002, vat_amount=250.5, deduction_type="rot")],
    )
    before = build_invoice_cash_lines(rot, "aktiebolag")["lines"]
    assert before[0]["account_number"] == "1930" and before[0]["debit_amount"] == D("876.75")
    lines = build_invoice_cash_lines(rot, "aktiebolag", None, "1930", 877)["lines"]
    assert rows(lines) == [["1930", 877, 0], ["1513", D("375.75"), 0], ["3001", 0, 1002], ["2611", 0, D("250.5")], ["3740", 0, D("0.25")]]
    assert balances(lines)

  def test_the_3740_line_carries_the_invoice_bag(self) -> None:
    lines = build_invoice_cash_lines(invoice(default_dimensions={"6": "P1"}), "aktiebolag", None, "1930", 1235)["lines"]
    assert next(line for line in lines if line["account_number"] == "3740")["dimensions"] == {"6": "P1"}


def test_invoice_cash_bank_sek_is_the_sek_row_amount() -> None:
  assert invoice_cash_bank_sek({"amount": 1235, "currency": "SEK"}) == 1235
  assert invoice_cash_bank_sek({"amount": 107.39, "currency": "EUR"}) is None
  assert invoice_cash_bank_sek(None) is None


_TX = {"id": "tx-1", "cash_account_id": None, "date": "2026-09-15", "amount": 1235, "currency": "SEK"}


@pytest.mark.asyncio
async def test_a_sek_bank_row_1930_is_the_row_amount_3740_the_gap(captured: Captured) -> None:
  await create_invoice_cash_entry(None, "company-1", "user-1", invoice(), "2026-09-15", "aktiebolag", None, "1930", _TX)  # type: ignore[arg-type]
  input_ = captured.input
  assert input_["source_type"] == "invoice_cash_payment"
  assert rows(input_["lines"]) == [["1930", 1235, 0], ["3001", 0, D("987.65")], ["2611", 0, D("246.91")], ["3740", 0, D("0.44")]]


@pytest.mark.asyncio
async def test_no_bank_row_books_the_customer_share_no_3740(captured: Captured) -> None:
  await create_invoice_cash_entry(None, "company-1", "user-1", invoice(), "2026-09-15", "aktiebolag")  # type: ignore[arg-type]
  input_ = captured.input
  assert input_["lines"][0]["account_number"] == "1930" and input_["lines"][0]["debit_amount"] == D("1234.56")
  assert not any(line["account_number"] == "3740" for line in input_["lines"])
