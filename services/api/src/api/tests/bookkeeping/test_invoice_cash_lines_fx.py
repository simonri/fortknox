"""lib/bookkeeping/__tests__/invoice-cash-lines-fx.test.ts: kontantmetoden bank match of a foreign-currency invoice
(crm#1551). The cash entry books the bank leg at the SEK that arrived on the matched row, revenue and moms at the
invoice's own rate, and the gap as the realised kursvinst (3960) or kursförlust (7960). It used to book the bank leg at
the invoice's rate, so 1930 disagreed with the bank statement and no kursdiff was booked.

The kursdiff is invoice-lines.ts at f55bc8614 (bookkeeping.delta.21): those cases are behind the pin, the rest run.
"""

from typing import Any

import pytest
from api.bookkeeping.invoice_entries import create_invoice_cash_entry
from api.bookkeeping.invoice_lines import build_invoice_cash_lines, invoice_cash_bank_sek
from api.bookkeeping.invoice_payment_lines import build_invoice_match_clearing_lines
from api.money import to_double
from api.tests.bookkeeping.invoice_fakes import Captured, fake_invoice_owner_stubs
from api.tests.port_manifest import behind_pin

INVOICE_LINES_HEAD = behind_pin("files", "src/lib/bookkeeping/invoice-lines.ts", "buildInvoiceCashLines books a foreign bank match's kursdiff (crm#1551)")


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
    "unit_price": 400,
    "line_total": 400,
    "vat_rate": 0,
    "vat_amount": 0,
    "sort_order": 0,
    "created_at": "2026-10-01",
    **overrides,
  }


def eur_invoice(**overrides: Any) -> dict[str, Any]:
  """400 EUR, tjänst till annat EU-land, booked at 11,2645: 4 505,80 kr."""
  return {
    "id": "inv-1",
    "invoice_number": "2026-101",
    "total": 400,
    "total_sek": None,
    "subtotal": 400,
    "subtotal_sek": None,
    "vat_amount": 0,
    "vat_amount_sek": None,
    "currency": "EUR",
    "exchange_rate": 11.2645,
    "vat_treatment": "reverse_charge",
    "items": [item()],
    **overrides,
  }


def rows(lines: list[dict[str, Any]]) -> list[list[Any]]:
  return [[line["account_number"], to_double(line["debit_amount"]), to_double(line["credit_amount"])] for line in lines]


def balances(lines: list[dict[str, Any]]) -> bool:
  debit = credit = 0.0
  for line in lines:
    debit = debit + to_double(line["debit_amount"])
    credit = credit + to_double(line["credit_amount"])
  return round((debit - credit) * 100) == 0 and debit > 0 and credit > 0


def find(lines: list[dict[str, Any]], account: str) -> dict[str, Any] | None:
  return next((line for line in lines if line["account_number"] == account), None)


def debit_of(lines: list[dict[str, Any]], account: str) -> float | None:
  line = find(lines, account)
  return to_double(line["debit_amount"]) if line else None


class TestBuildInvoiceCashLinesForeignInvoiceWithAKnownSekBankAmount:
  @INVOICE_LINES_HEAD
  def test_bank_below_the_invoice_rate_1930_takes_the_bank_revenue_the_invoice_rate_7960_the_loss(self) -> None:
    lines = build_invoice_cash_lines(eur_invoice(), "aktiebolag", None, "1930", 4393.89)["lines"]
    assert rows(lines) == [["1930", 4393.89, 0], ["3308", 0, 4505.8], ["7960", 111.91, 0]]
    assert balances(lines)

  @INVOICE_LINES_HEAD
  def test_bank_above_the_invoice_rate_3960_credits_the_gain(self) -> None:
    lines = build_invoice_cash_lines(eur_invoice(), "aktiebolag", None, "1930", 4560.2)["lines"]
    assert rows(lines) == [["1930", 4560.2, 0], ["3308", 0, 4505.8], ["3960", 0, 54.4]]
    assert balances(lines)

  @INVOICE_LINES_HEAD
  def test_moms_stays_at_the_invoice_rate_only_the_bank_leg_and_the_kursdiff_follow_the_bank(self) -> None:
    # 100 EUR + 25 EUR moms at 11,50 = 1 437,50; 1 410,00 arrived.
    standard = eur_invoice(
      total=125,
      subtotal=100,
      vat_amount=25,
      exchange_rate=11.5,
      vat_treatment="standard_25",
      items=[item(unit_price=100, line_total=100, vat_rate=25, vat_amount=25)],
    )
    lines = build_invoice_cash_lines(standard, "aktiebolag", None, "1930", 1410)["lines"]
    without = build_invoice_cash_lines(standard, "aktiebolag", None, "1930")["lines"]
    assert [line for line in lines if line["account_number"] not in ("1930", "7960")] == [line for line in without if line["account_number"] != "1930"]
    assert debit_of(lines, "1930") == 1410
    assert debit_of(lines, "7960") == 27.5
    assert balances(lines)

  def test_a_bank_amount_equal_to_the_invoice_rate_share_books_no_kursdiff(self) -> None:
    lines = build_invoice_cash_lines(eur_invoice(), "aktiebolag", None, "1930", 4505.8)["lines"]
    assert lines == build_invoice_cash_lines(eur_invoice(), "aktiebolag", None, "1930")["lines"]
    assert not any(line["account_number"] in ("3960", "7960") for line in lines)

  @INVOICE_LINES_HEAD
  def test_never_oresavrundning_on_a_foreign_invoice_a_sub_krona_gap_is_kursdiff_not_3740(self) -> None:
    lines = build_invoice_cash_lines(eur_invoice(), "aktiebolag", None, "1930", 4505.5)["lines"]
    assert not any(line["account_number"] == "3740" for line in lines)
    assert debit_of(lines, "7960") == 0.3

  @INVOICE_LINES_HEAD
  def test_the_kursdiff_line_carries_the_invoice_bag_like_the_other_legs(self) -> None:
    tagged = eur_invoice(default_dimensions={"6": "P1"})
    lines = build_invoice_cash_lines(tagged, "aktiebolag", None, "1930", 4393.89)["lines"]
    line = find(lines, "7960")
    assert line is not None and line["dimensions"] == {"6": "P1"}

  @INVOICE_LINES_HEAD
  def test_books_the_same_bank_leg_and_kursdiff_as_the_faktureringsmetoden_clearing_of_the_same_payment(self) -> None:
    cash = build_invoice_cash_lines(eur_invoice(), "aktiebolag", None, "1930", 4393.89)["lines"]
    clearing = build_invoice_match_clearing_lines(
      {"amount": 4393.89, "amount_sek": None, "currency": "SEK", "exchange_rate": None},
      {"currency": "EUR", "exchange_rate": 11.2645, "remaining_amount": 400, "total": 400, "paid_amount": 0, "invoice_number": "2026-101"},
      400,
      "1930",
    )["lines"]
    assert debit_of(cash, "1930") == debit_of(clearing, "1930")
    assert debit_of(cash, "7960") == debit_of(clearing, "7960")


class TestCreateInvoiceCashEntryForeignInvoiceMatchedToABankRow:
  @INVOICE_LINES_HEAD
  @pytest.mark.asyncio
  async def test_a_sek_row_every_match_door_1930_is_the_row_amount_7960_the_gap(self, captured: Captured) -> None:
    tx = {"id": "tx-1", "cash_account_id": None, "date": "2026-10-27", "amount": 4393.89, "currency": "SEK"}
    await create_invoice_cash_entry(None, "company-1", "user-1", eur_invoice(), "2026-10-27", "aktiebolag", None, "1930", tx)  # type: ignore[arg-type]
    input_ = captured.input
    assert input_["source_type"] == "invoice_cash_payment"
    assert rows(input_["lines"]) == [["1930", 4393.89, 0], ["3308", 0, 4505.8], ["7960", 111.91, 0]]
    assert balances(input_["lines"])

  @pytest.mark.asyncio
  async def test_no_bank_row_mark_paid_the_customer_share_at_the_invoice_rate_as_before(self, captured: Captured) -> None:
    await create_invoice_cash_entry(None, "company-1", "user-1", eur_invoice(), "2026-10-27", "aktiebolag", None, "1930")  # type: ignore[arg-type]
    assert rows(captured.input["lines"]) == [["1930", 4505.8, 0], ["3308", 0, 4505.8]]

  def test_a_row_on_a_foreign_currency_account_has_no_sek_amount_here_unchanged_entry(self) -> None:
    assert invoice_cash_bank_sek({"amount": 400, "currency": "EUR"}) is None
