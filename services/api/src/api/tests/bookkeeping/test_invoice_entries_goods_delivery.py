"""lib/bookkeeping/__tests__/invoice-entries-goods-delivery.test.ts: goods delivered abroad (#2906) book the goods
revenue accounts 3105 (ruta 36) / 3108 (ruta 35) instead of 3305 / 3308; every invoice without a delivery country books
as before."""

from typing import Any, cast

import pytest
from api.bookkeeping.invoice_entries import create_credit_note_journal_entry, create_invoice_cash_entry, create_invoice_journal_entry, get_revenue_account
from api.money import to_double
from api.reports.service import ACCOUNT_RUTA
from api.tests.bookkeeping.invoice_fakes import Captured
from api.tests.port_manifest import behind_pin


def make_item(**overrides: Any) -> dict[str, Any]:
  return {
    "id": "item-1",
    "invoice_id": "inv-1",
    "sort_order": 0,
    "description": "Pallställ",
    "quantity": 2,
    "unit": "st",
    "unit_price": 5000,
    "line_total": 10000,
    "vat_rate": 0,
    "vat_amount": 0,
    **overrides,
  }


def make_invoice(**overrides: Any) -> dict[str, Any]:
  return {
    "id": "inv-1",
    "invoice_number": "1001",
    "invoice_date": "2026-09-27",
    "due_date": "2026-10-27",
    "currency": "SEK",
    "exchange_rate": None,
    "subtotal": 10000,
    "subtotal_sek": 10000,
    "vat_amount": 0,
    "vat_amount_sek": 0,
    "total": 10000,
    "total_sek": 10000,
    "vat_treatment": "export",
    "vat_rate": 0,
    "moms_ruta": "36",
    "status": "sent",
    "credited_invoice_id": None,
    "document_type": "invoice",
    "items": [make_item()],
    **overrides,
  }


def revenue_accounts(input_: dict[str, Any]) -> list[str]:
  return [line["account_number"] for line in input_["lines"] if line["account_number"].startswith("3")]


def expect_balanced(input_: dict[str, Any]) -> None:
  debit = credit = 0.0
  for line in input_["lines"]:
    debit = debit + to_double(line["debit_amount"])
    credit = credit + to_double(line["credit_amount"])
  assert round(debit * 100) == round(credit * 100)
  assert debit > 0


def line(input_: dict[str, Any], account: str) -> dict[str, Any]:
  return next(entry for entry in input_["lines"] if entry["account_number"] == account)


# invoice-accounts.ts at f55bc8614 (bookkeeping.delta.20) takes `{ goods }` in place of the delivery country; the
# options object is passed as the TS passes it, so `{"goods": False}` books the services account only from that chunk on.
INVOICE_ACCOUNTS_HEAD = behind_pin("files", "src/lib/bookkeeping/invoice-accounts.ts", "getRevenueAccount takes { goods }")
revenue_account = cast(Any, get_revenue_account)


class TestGetRevenueAccountWithAGoodsDeliveryAbroad:
  @INVOICE_ACCOUNTS_HEAD
  def test_books_goods_on_3105_3108_and_services_on_3305_3308(self) -> None:
    assert revenue_account("export", "aktiebolag", {"goods": True}) == "3105"
    assert revenue_account("reverse_charge", "aktiebolag", {"goods": True}) == "3108"
    assert revenue_account("export", "aktiebolag", {"goods": False}) == "3305"
    assert revenue_account("reverse_charge", "aktiebolag") == "3308"

  def test_does_not_touch_the_domestic_treatments(self) -> None:
    assert revenue_account("standard_25", "aktiebolag", {"goods": True}) == "3001"
    assert revenue_account("exempt", "aktiebolag", {"goods": True}) == "3004"

  def test_lands_each_account_in_the_box_the_invoice_header_names(self) -> None:
    assert ACCOUNT_RUTA[revenue_account("export", "aktiebolag", {"goods": True})]["box"] == "ruta36"
    assert ACCOUNT_RUTA[revenue_account("reverse_charge", "aktiebolag", {"goods": True})]["box"] == "ruta35"


@pytest.mark.asyncio
async def test_export_of_goods_debit_1510_credit_3105_no_output_vat(captured: Captured) -> None:
  await create_invoice_journal_entry(None, "company-1", "user-1", make_invoice(delivery_country="NO"), "aktiebolag")  # type: ignore[arg-type]
  input_ = captured.input
  assert revenue_accounts(input_) == ["3105"]
  assert line(input_, "3105")["credit_amount"] == 10000
  assert line(input_, "1510")["debit_amount"] == 10000
  assert not any(entry["account_number"].startswith("26") for entry in input_["lines"])
  expect_balanced(input_)


@pytest.mark.asyncio
async def test_intra_eu_supply_of_goods_credits_3108(captured: Captured) -> None:
  invoice = make_invoice(vat_treatment="reverse_charge", moms_ruta="35", delivery_country="DE")
  await create_invoice_journal_entry(None, "company-1", "user-1", invoice, "aktiebolag")  # type: ignore[arg-type]
  assert revenue_accounts(captured.input) == ["3108"]


@pytest.mark.asyncio
async def test_without_a_delivery_country_books_the_services_accounts(captured: Captured) -> None:
  await create_invoice_journal_entry(None, "company-1", "user-1", make_invoice(delivery_country=None), "aktiebolag")  # type: ignore[arg-type]
  await create_invoice_journal_entry(None, "company-1", "user-1", make_invoice(vat_treatment="reverse_charge", moms_ruta="39"), "aktiebolag")  # type: ignore[arg-type]
  assert revenue_accounts(captured.inputs[0]) == ["3305"]
  assert revenue_accounts(captured.inputs[1]) == ["3308"]


@pytest.mark.asyncio
async def test_a_swedish_header_ignores_a_stored_delivery_country(captured: Captured) -> None:
  invoice = make_invoice(
    vat_treatment="standard_25",
    moms_ruta="05",
    delivery_country="NO",
    vat_amount=2500,
    vat_amount_sek=2500,
    total=12500,
    total_sek=12500,
    items=[make_item(vat_rate=25, vat_amount=2500)],
  )
  await create_invoice_journal_entry(None, "company-1", "user-1", invoice, "aktiebolag")  # type: ignore[arg-type]
  input_ = captured.input
  assert revenue_accounts(input_) == ["3001"]
  assert line(input_, "2611")["credit_amount"] == 2500
  expect_balanced(input_)


@pytest.mark.asyncio
async def test_the_header_only_fallback_takes_the_goods_account_too(captured: Captured) -> None:
  await create_invoice_journal_entry(None, "company-1", "user-1", make_invoice(delivery_country="NO", items=[]), "aktiebolag")  # type: ignore[arg-type]
  assert revenue_accounts(captured.input) == ["3105"]


@pytest.mark.asyncio
async def test_the_credit_note_reverses_the_goods_account(captured: Captured) -> None:
  credit_note = make_invoice(
    id="cn-1",
    invoice_number="KR-1001",
    credited_invoice_id="inv-1",
    subtotal=-10000,
    subtotal_sek=-10000,
    total=-10000,
    total_sek=-10000,
    delivery_country="NO",
    items=[make_item(unit_price=-5000, line_total=-10000)],
  )
  await create_credit_note_journal_entry(None, "company-1", "user-1", credit_note, "aktiebolag")  # type: ignore[arg-type]
  input_ = captured.input
  assert line(input_, "3105")["debit_amount"] == 10000
  assert line(input_, "1510")["credit_amount"] == 10000
  expect_balanced(input_)


@pytest.mark.asyncio
async def test_kontantmetoden_recognises_the_goods_export_on_3105_at_payment(captured: Captured) -> None:
  await create_invoice_cash_entry(None, "company-1", "user-1", make_invoice(delivery_country="NO"), "2026-10-15", "aktiebolag", None, "1930")  # type: ignore[arg-type]
  input_ = captured.input
  assert revenue_accounts(input_) == ["3105"]
  expect_balanced(input_)
