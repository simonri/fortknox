"""lib/bookkeeping/__tests__/supplier-bank-match-entry.test.ts: what the dashboard and v1 POSTs book
(createSupplierBankMatchEntry) is what the preview shows (buildSupplierBankMatchLines), for every booking shape the
plan returns, and every input the plan carries reaches the builder. Runs the real builders; only the engine's two
DB-touching functions are replaced (the `captured` fixture), and the owner stubs are faked while they are PortStubs."""

from decimal import Decimal
from typing import Any

import pytest
from api.bookkeeping.supplier_bank_match_entry import build_supplier_bank_match_lines, create_supplier_bank_match_entry
from api.money import to_double
from api.tests.bookkeeping.invoice_fakes import Captured
from api.tests.bookkeeping.supplier_fakes import fake_supplier_owner_stubs
from api.tests.fixtures.accounted_rows import make_supplier, make_supplier_invoice

pytestmark = pytest.mark.asyncio


@pytest.fixture(autouse=True)
def _owners(captured: Captured, monkeypatch: pytest.MonkeyPatch) -> None:
  fake_supplier_owner_stubs(monkeypatch)


TRANSACTION = {"id": "tx-1", "cash_account_id": None, "date": "2026-09-15", "amount": -1010, "currency": "SEK"}

ITEM = {
  "id": "item-1",
  "supplier_invoice_id": "si-1",
  "sort_order": 0,
  "description": "Kontorsmaterial",
  "quantity": 1,
  "unit": "st",
  "unit_price": 800,
  "line_total": 800,
  "account_number": "6110",
  "vat_code": None,
  "vat_rate": 0.25,
  "vat_amount": 200,
  "reverse_charge_rate": None,
  "created_at": "2026-09-01T00:00:00Z",
}


def invoice(**overrides: Any) -> dict[str, Any]:
  return make_supplier_invoice(
    **{
      "subtotal": 800,
      "vat_amount": 200,
      "total": 1000,
      "remaining_amount": 1000,
      "registration_journal_entry_id": "je-registration",
      "default_dimensions": {"6": "P1"},
      "supplier": make_supplier(name="Leverantor AB"),
      "items": [dict(ITEM)],
      **overrides,
    }
  )


def shape(lines: list[dict[str, Any]]) -> list[list[Any]]:
  return [[line["account_number"], to_double(line["debit_amount"]), to_double(line["credit_amount"])] for line in lines]


async def book_and_preview(captured: Captured, inv: dict[str, Any], booking: dict[str, Any]) -> tuple[dict[str, Any], dict[str, Any]]:
  entry = await create_supplier_bank_match_entry(
    None, "company-1", "user-1", {"invoice": inv, "booking": booking, "paymentAccount": "1930", "transaction": TRANSACTION}
  )  # type: ignore[arg-type]
  assert entry is not None
  return captured.inputs[0], build_supplier_bank_match_lines(inv, booking, "1930")


async def test_sek_clearing_with_a_fee_on_top(captured: Captured) -> None:
  input_, preview = await book_and_preview(captured, invoice(), {"kind": "clearing", "paymentAmount": 1000, "sekClearingDebt": 1000, "bankFeeSek": 10})
  assert input_["source_type"] == "supplier_invoice_paid"
  assert "Leverantor AB" in input_["description"]
  assert [ctx["transaction_id"] for ctx in input_["bank_booking_context"]] == ["tx-1"]
  assert shape(input_["lines"]) == [["2440", 1000, 0], ["1930", 0, 1010], ["6570", 10, 0]]
  assert all((line.get("dimensions") or {}).get("6") == "P1" for line in input_["lines"])
  assert input_["lines"] == preview["lines"]


async def test_sek_clearing_of_a_whole_krona_payment_books_the_ore_residual_on_3740(captured: Captured) -> None:
  input_, preview = await book_and_preview(
    captured, invoice(total=1234.44, remaining_amount=1234.44), {"kind": "clearing", "paymentAmount": 1234, "sekClearingDebt": 1234.44, "bankFeeSek": 0}
  )
  assert shape(input_["lines"]) == [["2440", 1234.44, 0], ["1930", 0, 1234], ["3740", 0, 0.44]]
  assert preview["oreDiffSek"] == Decimal("0.44")
  assert input_["lines"] == preview["lines"]


async def test_foreign_clearing_books_the_kursdifferens_and_the_fee(captured: Captured) -> None:
  input_, preview = await book_and_preview(
    captured,
    invoice(currency="EUR", exchange_rate=11, total=100, remaining_amount=100),
    {"kind": "clearing", "paymentAmount": 1100, "exchangeRateDifference": 50, "bankFeeSek": 12},
  )
  assert shape(input_["lines"]) == [["2440", 1100, 0], ["1930", 0, 1062], ["3960", 0, 50], ["6570", 12, 0]]
  assert input_["lines"] == preview["lines"]


async def test_kontantmetoden_books_expense_and_vat_at_payment_with_the_fee(captured: Captured) -> None:
  input_, preview = await book_and_preview(captured, invoice(registration_journal_entry_id=None), {"kind": "cash", "settledBankSek": 1000, "bankFeeSek": 10})
  assert input_["source_type"] == "supplier_invoice_cash_payment"
  assert shape(input_["lines"]) == [["6110", 800, 0], ["2641", 200, 0], ["1930", 0, 1010], ["6570", 10, 0]]
  assert input_["lines"] == preview["lines"]


async def test_kontantmetoden_folds_the_payment_rate_residual_into_the_last_of_equal_expense_lines(captured: Captured) -> None:
  """Not a TS case: two equal expense lines at the implied payment-date rate (2201.01 / 200) round to 1100.51 each;
  the -0.01 residual goes to the last of the largest (the TS's `b >= a` reduce). Values from Node."""
  inv = invoice(
    currency="EUR",
    exchange_rate=11,
    total=200,
    vat_treatment="exempt",
    default_dimensions=None,
    supplier=None,
    items=[
      {**ITEM, "line_total": 100, "vat_rate": 0, "vat_amount": 0},
      {**ITEM, "id": "item-2", "account_number": "6212", "line_total": 100, "vat_rate": 0, "vat_amount": 0},
    ],
  )
  preview = build_supplier_bank_match_lines(inv, {"kind": "cash", "settledBankSek": 2201.01}, "1930")
  assert shape(preview["lines"]) == [["6110", 1100.51, 0], ["6212", 1100.5, 0], ["1930", 0, 2201.01]]
