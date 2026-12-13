"""lib/bookkeeping/__tests__/invoice-entries-domestic-reverse-charge.test.ts: a domestic reverse charge sale
(byggtjänster, ML 16 kap. 13 §) books its revenue on 3231 (ruta 41) with no output VAT, through every verifikat path.

reverse_charge_domestic arrives in invoice-accounts.ts (bookkeeping.delta.20) and invoice-lines.ts (bookkeeping.delta.21)
at f55bc8614: the cases are behind the pin until both close.
"""

from typing import Any

import pytest
from api.bookkeeping.invoice_entries import create_credit_note_journal_entry, create_invoice_cash_entry, create_invoice_journal_entry, get_revenue_account
from api.bookkeeping.invoice_lines import generate_per_rate_lines
from api.money import to_double
from api.reports.service import ACCOUNT_RUTA
from api.tests.bookkeeping.invoice_fakes import Captured
from api.tests.port_manifest import behind_pin

INVOICE_ACCOUNTS_HEAD = behind_pin("files", "src/lib/bookkeeping/invoice-accounts.ts", "getRevenueAccount books reverse_charge_domestic on 3231")
INVOICE_LINES_HEAD = behind_pin("files", "src/lib/bookkeeping/invoice-lines.ts", "reverse_charge_domestic lines never defer, never take a line override")


def make_item(**overrides: Any) -> dict[str, Any]:
  return {
    "id": "item-1",
    "invoice_id": "inv-1",
    "sort_order": 0,
    "description": "Snickeriarbete, kök",
    "quantity": 10,
    "unit": "tim",
    "unit_price": 800,
    "line_total": 8000,
    "vat_rate": 0,
    "vat_amount": 0,
    "created_at": "2026-10-05T00:00:00Z",
    **overrides,
  }


def make_invoice(**overrides: Any) -> dict[str, Any]:
  return {
    "id": "inv-1",
    "user_id": "user-1",
    "customer_id": "cust-1",
    "invoice_number": "1001",
    "invoice_date": "2026-10-05",
    "due_date": "2026-11-04",
    "currency": "SEK",
    "exchange_rate": None,
    "exchange_rate_date": None,
    "subtotal": 8000,
    "subtotal_sek": 8000,
    "vat_amount": 0,
    "vat_amount_sek": 0,
    "total": 8000,
    "total_sek": 8000,
    "vat_treatment": "reverse_charge_domestic",
    "vat_rate": 0,
    "moms_ruta": "41",
    "reverse_charge_text": "Omvänd betalningsskyldighet, byggtjänster, ML 16 kap. 13 §",
    "vat_treatment_override": "reverse_charge_domestic",
    "delivery_country": None,
    "your_reference": None,
    "our_reference": None,
    "notes": None,
    "status": "sent",
    "credited_invoice_id": None,
    "document_type": "invoice",
    "created_at": "2026-10-05T00:00:00Z",
    "updated_at": "2026-10-05T00:00:00Z",
    "items": [make_item()],
    **overrides,
  }


def revenue_accounts(input_: dict[str, Any]) -> list[str]:
  return [line["account_number"] for line in input_["lines"] if line["account_number"].startswith("3")]


def amount(input_: dict[str, Any], account: str, side: str) -> float | None:
  line = next((entry for entry in input_["lines"] if entry["account_number"] == account), None)
  return to_double(line[side]) if line else None


def no_output_vat(input_: dict[str, Any]) -> bool:
  return not any(line["account_number"].startswith("26") for line in input_["lines"])


def expect_balanced(input_: dict[str, Any]) -> None:
  debit = credit = 0.0
  for line in input_["lines"]:
    debit = debit + to_double(line["debit_amount"])
    credit = credit + to_double(line["credit_amount"])
  assert round(debit * 100) / 100 == round(credit * 100) / 100
  assert debit > 0


class TestGetRevenueAccountForDomesticReverseCharge:
  @INVOICE_ACCOUNTS_HEAD
  def test_books_3231_for_every_legal_form_and_3231_is_ruta_41(self) -> None:
    for entity_type in ["aktiebolag", "enskild_firma", "ideell_forening", "ekonomisk_forening"]:
      assert get_revenue_account("reverse_charge_domestic", entity_type) == "3231"
    assert ACCOUNT_RUTA["3231"]["box"] == "ruta41"


# Every verifikat case needs both chunks, except the header-only fallback, which only needs the account.
@pytest.mark.asyncio
class TestTheVerifikatOfADomesticReverseChargeInvoice:
  @INVOICE_ACCOUNTS_HEAD
  @INVOICE_LINES_HEAD
  async def test_debit_1510_credit_3231_no_output_vat(self, captured: Captured) -> None:
    await create_invoice_journal_entry(None, "company-1", "user-1", make_invoice(), "aktiebolag")  # type: ignore[arg-type]
    input_ = captured.input
    assert revenue_accounts(input_) == ["3231"]
    assert amount(input_, "3231", "credit_amount") == 8000
    assert amount(input_, "1510", "debit_amount") == 8000
    assert no_output_vat(input_)
    expect_balanced(input_)

  @INVOICE_ACCOUNTS_HEAD
  @INVOICE_LINES_HEAD
  async def test_a_per_line_account_override_does_not_move_the_sale_out_of_ruta_41(self, captured: Captured) -> None:
    await create_invoice_journal_entry(None, "company-1", "user-1", make_invoice(items=[make_item(revenue_account="3011")]), "aktiebolag")  # type: ignore[arg-type]
    assert revenue_accounts(captured.input) == ["3231"]

  @INVOICE_ACCOUNTS_HEAD
  async def test_the_header_only_fallback_no_items_books_3231_too(self, captured: Captured) -> None:
    await create_invoice_journal_entry(None, "company-1", "user-1", make_invoice(items=[]), "aktiebolag")  # type: ignore[arg-type]
    assert revenue_accounts(captured.input) == ["3231"]

  @INVOICE_ACCOUNTS_HEAD
  @INVOICE_LINES_HEAD
  async def test_the_credit_note_reverses_3231(self, captured: Captured) -> None:
    credit_note = make_invoice(
      id="cn-1",
      invoice_number="KR-1001",
      credited_invoice_id="inv-1",
      subtotal=-8000,
      subtotal_sek=-8000,
      total=-8000,
      total_sek=-8000,
      items=[make_item(unit_price=-800, line_total=-8000)],
    )
    await create_credit_note_journal_entry(None, "company-1", "user-1", credit_note, "aktiebolag")  # type: ignore[arg-type]
    input_ = captured.input
    assert amount(input_, "3231", "debit_amount") == 8000
    assert amount(input_, "1510", "credit_amount") == 8000
    assert no_output_vat(input_)
    expect_balanced(input_)

  @INVOICE_ACCOUNTS_HEAD
  @INVOICE_LINES_HEAD
  async def test_kontantmetoden_recognises_the_sale_on_3231_at_payment(self, captured: Captured) -> None:
    await create_invoice_cash_entry(None, "company-1", "user-1", make_invoice(), "2026-10-20", "enskild_firma", None, "1930")  # type: ignore[arg-type]
    input_ = captured.input
    assert revenue_accounts(input_) == ["3231"]
    assert no_output_vat(input_)
    expect_balanced(input_)


class TestPeriodiseringNeverDefersADomesticReverseChargeLine:
  @INVOICE_ACCOUNTS_HEAD
  @INVOICE_LINES_HEAD
  def test_books_3231_not_the_29xx_interim_account_even_when_the_line_carries_a_period(self) -> None:
    lines = generate_per_rate_lines(
      [make_item(accrual_period_start="2026-10-01", accrual_period_end="2027-03-31")],
      "reverse_charge_domestic",
      "aktiebolag",
      "1001",
      "SEK",
      None,
      defer_accruals=True,
    )
    assert [line["account_number"] for line in lines] == ["3231"]
