"""lib/bookkeeping/__tests__/invoice-accrual-booking.test.ts: periodisering booking behaviour. Lines with an accrual
period book their net to the 17xx/29xx interim account instead of the P&L account, while VAT and AR/AP lines stay
untouched, on the supplier registration and credit note and on the customer invoice and credit note.

Accounted mocked the engine (`captured` here) and replaced generateSalesVatLines with a builder that books the same
2611/2621/2631 amount (roundOre(base x rate)); the real builder runs here.
"""

from typing import Any

import pytest
from api.bookkeeping.invoice_entries import create_credit_note_journal_entry, create_invoice_journal_entry
from api.bookkeeping.supplier_invoice_entries import create_supplier_credit_note_entry, create_supplier_invoice_registration_entry
from api.money import round_ore_double, to_double
from api.tests.bookkeeping.invoice_fakes import Captured
from api.tests.bookkeeping.supplier_fakes import fake_supplier_owner_stubs
from api.tests.fixtures.accounted_rows import make_supplier_invoice

pytestmark = pytest.mark.asyncio

ACCRUAL = {"accrual_period_start": "2026-01-01", "accrual_period_end": "2026-12-31"}


@pytest.fixture(autouse=True)
def _owners(captured: Captured, monkeypatch: pytest.MonkeyPatch) -> None:
  fake_supplier_owner_stubs(monkeypatch)


def make_supplier_item(**overrides: Any) -> dict[str, Any]:
  line_total = overrides.get("line_total", 12000)
  vat_rate = overrides.get("vat_rate", 0.25)
  return {
    "id": "si-item-1",
    "supplier_invoice_id": "si-1",
    "sort_order": 0,
    "description": "Företagsförsäkring 2026",
    "quantity": 1,
    "unit": "st",
    "unit_price": line_total,
    "line_total": line_total,
    "account_number": "6310",
    "vat_code": None,
    "vat_rate": vat_rate,
    "vat_amount": overrides["vat_amount"] if "vat_amount" in overrides else round_ore_double(line_total * vat_rate),
    "reverse_charge_rate": None,
    "created_at": "2026-01-15T00:00:00Z",
    **overrides,
  }


def make_customer_invoice(**overrides: Any) -> dict[str, Any]:
  return {
    "id": "inv-1",
    "user_id": "user-1",
    "customer_id": "cust-1",
    "invoice_number": "F-100",
    "invoice_date": "2026-01-15",
    "due_date": "2026-02-14",
    "currency": "SEK",
    "exchange_rate": None,
    "subtotal": 12000,
    "subtotal_sek": None,
    "vat_amount": 3000,
    "vat_amount_sek": None,
    "total": 15000,
    "total_sek": None,
    "vat_treatment": "standard_25",
    "vat_rate": 25,
    "moms_ruta": "05",
    "status": "sent",
    "paid_at": None,
    "credited_invoice_id": None,
    "document_type": "invoice",
    "created_at": "2026-01-15T00:00:00Z",
    "updated_at": "2026-01-15T00:00:00Z",
    "items": [],
    **overrides,
  }


def make_customer_item(**overrides: Any) -> dict[str, Any]:
  return {
    "id": "item-1",
    "invoice_id": "inv-1",
    "sort_order": 0,
    "description": "Serviceavtal 2026",
    "quantity": 1,
    "unit": "st",
    "unit_price": 12000,
    "line_total": 12000,
    "vat_rate": 25,
    "vat_amount": 3000,
    "created_at": "2026-01-15T00:00:00Z",
    **overrides,
  }


def contains(lines: list[dict[str, Any]], account: str, **amounts: float) -> bool:
  """`toContainEqual(expect.objectContaining({account_number, <side>: n}))`."""
  return any(line["account_number"] == account and all(to_double(line[side]) == n for side, n in amounts.items()) for line in lines)


def has_account(lines: list[dict[str, Any]], account: str) -> bool:
  return any(line["account_number"] == account for line in lines)


# supplier invoice registration with periodisering


async def test_supplier_registration_debits_the_17xx_interim_account_instead_of_the_cost_account(captured: Captured) -> None:
  invoice = make_supplier_invoice(id="si-1", subtotal=12000, vat_amount=3000, total=15000)
  items = [make_supplier_item(**ACCRUAL, accrual_balance_account="1730")]
  await create_supplier_invoice_registration_entry({}, "company-1", "user-1", invoice, items, "swedish_business", "Försäkrings AB")  # type: ignore[arg-type]
  lines = captured.input["lines"]
  assert contains(lines, "1730", debit_amount=12000)
  assert not has_account(lines, "6310")
  assert contains(lines, "2641", debit_amount=3000)
  assert contains(lines, "2440", credit_amount=15000)


async def test_supplier_registration_falls_back_to_the_bas_conventional_interim_account(captured: Captured) -> None:
  items = [make_supplier_item(**ACCRUAL, accrual_balance_account=None)]
  await create_supplier_invoice_registration_entry({}, "company-1", "user-1", make_supplier_invoice(id="si-1"), items, "swedish_business")  # type: ignore[arg-type]
  # 6310 försäkring -> 1730 Förutbetalda försäkringspremier
  assert contains(captured.input["lines"], "1730", debit_amount=12000)


async def test_supplier_registration_books_mixed_deferred_and_ordinary_lines_side_by_side(captured: Captured) -> None:
  items = [
    make_supplier_item(**ACCRUAL, accrual_balance_account="1730"),
    make_supplier_item(id="si-item-2", sort_order=1, description="Kontorsmaterial", line_total=500, account_number="6110"),
  ]
  await create_supplier_invoice_registration_entry({}, "company-1", "user-1", make_supplier_invoice(id="si-1"), items, "swedish_business")  # type: ignore[arg-type]
  lines = captured.input["lines"]
  assert contains(lines, "1730", debit_amount=12000)
  assert contains(lines, "6110", debit_amount=500)


# supplier credit note with periodisering


async def test_supplier_credit_note_credits_the_interim_account_given_the_original_deferred_items(captured: Captured) -> None:
  credit_note = make_supplier_invoice(id="si-credit-1", is_credit_note=True)
  original_items = [make_supplier_item(**ACCRUAL, accrual_balance_account="1730")]
  await create_supplier_credit_note_entry({}, "company-1", "user-1", credit_note, original_items, "swedish_business")  # type: ignore[arg-type]
  lines = captured.input["lines"]
  assert contains(lines, "1730", credit_amount=12000)
  assert not has_account(lines, "6310")
  assert contains(lines, "2440", debit_amount=15000)


# customer invoice with periodisering


async def test_customer_invoice_credits_29xx_instead_of_revenue_output_vat_untouched(captured: Captured) -> None:
  invoice = make_customer_invoice(items=[make_customer_item(**ACCRUAL, accrual_balance_account="2970")])
  await create_invoice_journal_entry({}, "company-1", "user-1", invoice, "aktiebolag")  # type: ignore[arg-type]
  lines = captured.input["lines"]
  assert contains(lines, "1510", debit_amount=15000)
  assert contains(lines, "2970", credit_amount=12000)
  assert not has_account(lines, "3001")
  assert contains(lines, "2611", credit_amount=3000)


async def test_customer_invoice_keeps_ordinary_lines_on_revenue_accounts_next_to_deferred_lines(captured: Captured) -> None:
  invoice = make_customer_invoice(
    subtotal=13000,
    vat_amount=3250,
    total=16250,
    items=[
      make_customer_item(**ACCRUAL, accrual_balance_account="2970"),
      make_customer_item(id="item-2", sort_order=1, description="Konsulttimmar", unit_price=1000, line_total=1000, vat_amount=250),
    ],
  )
  await create_invoice_journal_entry({}, "company-1", "user-1", invoice, "aktiebolag")  # type: ignore[arg-type]
  lines = captured.input["lines"]
  assert contains(lines, "2970", credit_amount=12000)
  assert contains(lines, "3001", credit_amount=1000)


async def test_customer_invoice_never_defers_reverse_charge_lines(captured: Captured) -> None:
  invoice = make_customer_invoice(
    vat_treatment="reverse_charge",
    vat_amount=0,
    total=12000,
    items=[make_customer_item(vat_rate=0, vat_amount=0, **ACCRUAL, accrual_balance_account="2970")],
  )
  await create_invoice_journal_entry({}, "company-1", "user-1", invoice, "aktiebolag")  # type: ignore[arg-type]
  lines = captured.input["lines"]
  assert contains(lines, "3308", credit_amount=12000)
  assert not has_account(lines, "2970")


# customer credit note with periodisering


async def test_customer_credit_note_debits_the_interim_account_via_the_copied_accrual_fields(captured: Captured) -> None:
  credit_note = make_customer_invoice(
    id="kr-1",
    invoice_number="KR-F-100",
    subtotal=-12000,
    vat_amount=-3000,
    total=-15000,
    credited_invoice_id="inv-1",
    items=[make_customer_item(id="kr-item-1", invoice_id="kr-1", quantity=-1, line_total=-12000, vat_amount=-3000, **ACCRUAL, accrual_balance_account="2970")],
  )
  await create_credit_note_journal_entry({}, "company-1", "user-1", credit_note, "aktiebolag", "Kund AB", "A-42")  # type: ignore[arg-type]
  lines = captured.input["lines"]
  assert contains(lines, "2970", debit_amount=12000)
  assert not has_account(lines, "3001")
  assert contains(lines, "1510", credit_amount=15000)
