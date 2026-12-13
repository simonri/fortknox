"""lib/bookkeeping/__tests__/invoice-entries-outside-scope.test.ts: a räntefaktura (vat_treatment outside_scope) books
its dröjsmålsränta on the interest-income account 8313 with no output VAT, and 8313 is no ruta of the momsdeklaration.
Every booking path of a customer invoice (registration, credit note, kontantmetoden payment, header-only fallback) must
agree.

outside_scope arrives in invoice-accounts.ts (bookkeeping.delta.20) and invoice-lines.ts (bookkeeping.delta.21) at
f55bc8614. The registration case (its 'Dröjsmålsränta' line text) and the header-only fallback (no line account to
fall back from) are behind the pin until those close; the credit note and the cash entry already keep the line's 8313.
"""

from typing import Any

import pytest
from api.bookkeeping.invoice_entries import create_credit_note_journal_entry, create_invoice_cash_entry, create_invoice_journal_entry
from api.money import to_double
from api.reports.service import ACCOUNT_RUTA
from api.tests.bookkeeping.invoice_fakes import Captured
from api.tests.port_manifest import behind_pin

INVOICE_ACCOUNTS_HEAD = behind_pin(
  "files", "src/lib/bookkeeping/invoice-accounts.ts", "getRevenueAccount falls back to late_payment_interest_income (8313) under outside_scope"
)
INVOICE_LINES_HEAD = behind_pin(
  "files", "src/lib/bookkeeping/invoice-lines.ts", "outside_scope revenue lines read 'Dröjsmålsränta faktura <nr>' and keep their interest account"
)


def make_item(**overrides: Any) -> dict[str, Any]:
  return {
    "id": "item-1",
    "invoice_id": "inv-1",
    "sort_order": 0,
    "description": "Dröjsmålsränta faktura 1042",
    "quantity": 1,
    "unit": "st",
    "unit_price": 68.49,
    "line_total": 68.49,
    "vat_rate": 0,
    "vat_amount": 0,
    "revenue_account": "8313",
    "created_at": "2026-11-27T00:00:00Z",
    **overrides,
  }


def make_invoice(**overrides: Any) -> dict[str, Any]:
  return {
    "id": "inv-1",
    "user_id": "user-1",
    "customer_id": "cust-1",
    "invoice_number": "1060",
    "invoice_date": "2026-11-27",
    "due_date": "2026-12-27",
    "currency": "SEK",
    "exchange_rate": None,
    "exchange_rate_date": None,
    "subtotal": 68.49,
    "subtotal_sek": 68.49,
    "vat_amount": 0,
    "vat_amount_sek": 0,
    "total": 68.49,
    "total_sek": 68.49,
    "vat_treatment": "outside_scope",
    "vat_rate": 0,
    "moms_ruta": None,
    "reverse_charge_text": "Utanför svensk mervärdesskatt: ingen omsättning i Sverige",
    "vat_treatment_override": "outside_scope",
    "delivery_country": None,
    "is_late_interest_invoice": True,
    "your_reference": None,
    "our_reference": None,
    "notes": None,
    "status": "sent",
    "credited_invoice_id": None,
    "document_type": "invoice",
    "created_at": "2026-11-27T00:00:00Z",
    "updated_at": "2026-11-27T00:00:00Z",
    "items": [make_item()],
    **overrides,
  }


def line(input_: dict[str, Any], account: str) -> dict[str, Any] | None:
  return next((entry for entry in input_["lines"] if entry["account_number"] == account), None)


def is_revenue_account(account: str) -> bool:
  return len(account) == 4 and account.isdigit() and account.startswith("3")


def expect_interest_only(input_: dict[str, Any], side: str) -> None:
  interest = [entry for entry in input_["lines"] if entry["account_number"] == "8313"]
  assert len(interest) == 1
  assert to_double(interest[0]["credit_amount" if side == "credit" else "debit_amount"]) == 68.49
  assert not any(entry["account_number"].startswith("26") for entry in input_["lines"])
  assert not any(is_revenue_account(entry["account_number"]) for entry in input_["lines"])
  debit = credit = 0.0
  for entry in input_["lines"]:
    debit = debit + to_double(entry["debit_amount"])
    credit = credit + to_double(entry["credit_amount"])
  assert round(debit * 100) == round(credit * 100)


class TestTheVatDeclarationOfARantefaktura:
  def test_8313_is_no_ruta_of_the_momsdeklaration(self) -> None:
    assert ACCOUNT_RUTA.get("8313") is None


@pytest.mark.asyncio
class TestTheVerifikatOfARantefaktura:
  @INVOICE_ACCOUNTS_HEAD
  @INVOICE_LINES_HEAD
  async def test_debit_1510_credit_8313_no_output_vat_described_as_drojsmalsranta(self, captured: Captured) -> None:
    await create_invoice_journal_entry(None, "company-1", "user-1", make_invoice(), "aktiebolag")  # type: ignore[arg-type]
    input_ = captured.input
    expect_interest_only(input_, "credit")
    receivable = line(input_, "1510")
    assert receivable is not None and to_double(receivable["debit_amount"]) == 68.49
    interest = line(input_, "8313")
    assert interest is not None and interest["line_description"] == "Dröjsmålsränta faktura 1060"

  @INVOICE_ACCOUNTS_HEAD
  async def test_the_header_only_fallback_no_items_books_8313_too(self, captured: Captured) -> None:
    await create_invoice_journal_entry(None, "company-1", "user-1", make_invoice(items=[]), "aktiebolag")  # type: ignore[arg-type]
    expect_interest_only(captured.input, "credit")

  async def test_the_credit_note_reverses_8313(self, captured: Captured) -> None:
    credit_note = make_invoice(
      id="cn-1",
      invoice_number="KR-1060",
      credited_invoice_id="inv-1",
      subtotal=-68.49,
      subtotal_sek=-68.49,
      total=-68.49,
      total_sek=-68.49,
      items=[make_item(unit_price=-68.49, line_total=-68.49)],
    )
    await create_credit_note_journal_entry(None, "company-1", "user-1", credit_note, "aktiebolag")  # type: ignore[arg-type]
    input_ = captured.input
    expect_interest_only(input_, "debit")
    receivable = line(input_, "1510")
    assert receivable is not None and to_double(receivable["credit_amount"]) == 68.49

  async def test_kontantmetoden_recognises_the_interest_on_8313_at_payment(self, captured: Captured) -> None:
    await create_invoice_cash_entry(None, "company-1", "user-1", make_invoice(), "2026-12-20", "enskild_firma", None, "1930")  # type: ignore[arg-type]
    input_ = captured.input
    expect_interest_only(input_, "credit")
    bank = line(input_, "1930")
    assert bank is not None and to_double(bank["debit_amount"]) == 68.49
