"""The verifikat half of src/lib/supplier-invoices/__tests__/rounding-booking.test.ts (3, purchasing.api.06): the zero-VAT
3740 rounding item the editor saves is booked so the 2440 (or bank) line is the billed whole-krona total, VAT stays
unchanged, and only the editor's own rounding is kept out of the reverse-charge base.

The TS built the payload with buildSupplierInvoicePayload and booked its items through the real entry builders with the
engine mocked. The payload half is apps/web/src/lib/supplier-invoices/rounding-booking.test.ts, which pins
buildSupplierInvoicePayload to the item literals below (keep the two identical); the render half is
SupplierInvoiceReviewContent.test.tsx. Here the items are saved as the TS saved them and booked through
create_supplier_invoice_registration_entry and create_supplier_invoice_cash_entry, the engine replaced by the
bookkeeping tests' recorder (make_captured).
"""

from typing import Any

import pytest
from api.bookkeeping import chart_vat_treatments
from api.bookkeeping.supplier_invoice_entries import create_supplier_invoice_cash_entry, create_supplier_invoice_registration_entry
from api.money import round_ore_double, to_double
from api.tests.bookkeeping.invoice_fakes import Captured, make_captured
from api.tests.bookkeeping.supplier_fakes import fake_supplier_owner_stubs
from api.tests.fixtures.accounted_rows import make_supplier_invoice

pytestmark = pytest.mark.asyncio

# buildSupplierInvoicePayload's items for the form (16 000 + 45 at 25 %, rounding on), and for its reverse-charge
# variant (100.40 at a self-assessed 12 %, rounding on).
PAYLOAD_ITEMS = {
  False: [
    {"description": "Purchase", "amount": 16000, "account_number": "6110", "vat_rate": 0.25, "reverse_charge_rate": None},
    {"description": "Fee", "amount": 45, "account_number": "3540", "vat_rate": 0.25, "reverse_charge_rate": None},
    {"description": "Öresavrundning", "amount": -0.25, "account_number": "3740", "vat_rate": 0, "reverse_charge_rate": None},
  ],
  True: [
    {"description": "Purchase", "amount": 100.4, "account_number": "6110", "vat_rate": 0, "reverse_charge_rate": 0.12},
    {"description": "Öresavrundning", "amount": -0.4, "account_number": "3740", "vat_rate": 0, "reverse_charge_rate": 0.25},
  ],
}


@pytest.fixture
def captured(monkeypatch: pytest.MonkeyPatch) -> Captured:
  state = make_captured(monkeypatch)
  fake_supplier_owner_stubs(monkeypatch)

  async def no_momskoder(_session: Any, _company_id: Any) -> dict[str, Any]:
    return {}

  monkeypatch.setattr(chart_vat_treatments, "fetch_chart_vat_treatments", no_momskoder)
  return state


def saved(payload_items: list[dict[str, Any]], *, rounded: bool) -> list[dict[str, Any]]:
  """The supplier_invoice_items rows the create endpoint stores for the payload items."""
  return [
    {
      **item,
      "id": f"item-{i}",
      "supplier_invoice_id": "invoice-1",
      "sort_order": i,
      "line_total": round_ore_double(item["amount"]) if rounded else item["amount"],
      "quantity": 1,
      "unit_price": item["amount"],
      "unit": "st",
      "vat_code": None,
      "vat_amount": round_ore_double(item["amount"] * item["vat_rate"]) if rounded else 0,
      "created_at": "2026-09-01T00:00:00Z",
    }
    for i, item in enumerate(payload_items)
  ]


def find(lines: list[dict[str, Any]], account: str) -> dict[str, Any]:
  return next(line for line in lines if line["account_number"] == account)


@pytest.mark.parametrize("reverse_charge", [False, True])
async def test_saves_the_previewed_payable_and_keeps_vat_unchanged(captured: Captured, reverse_charge: bool) -> None:
  items = saved(PAYLOAD_ITEMS[reverse_charge], rounded=True)
  subtotal = round_ore_double(sum(item["line_total"] for item in items))
  vat = round_ore_double(sum(item["vat_amount"] for item in items))
  total = round_ore_double(subtotal + vat)
  invoice = make_supplier_invoice(
    subtotal=subtotal,
    vat_amount=vat,
    total=total,
    remaining_amount=total,
    reverse_charge=reverse_charge,
    vat_treatment="reverse_charge" if reverse_charge else "standard_25",
  )
  await create_supplier_invoice_registration_entry(None, "company-1", "user-1", invoice, items, "swedish_business")  # type: ignore[arg-type]
  await create_supplier_invoice_cash_entry(None, "company-1", "user-1", invoice, items, "2026-09-21", "swedish_business", None, "1930")  # type: ignore[arg-type]
  for i, anchor in enumerate(["2440", "1930"]):
    lines = captured.inputs[i]["lines"]
    assert to_double(find(lines, anchor)["credit_amount"]) == (100 if reverse_charge else 20056)
    assert to_double(find(lines, "3740")["credit_amount"]) == (0.4 if reverse_charge else 0.25)
    assert to_double(find(lines, "2647" if reverse_charge else "2641")["debit_amount"]) == (12.05 if reverse_charge else 4011.25)
    assert round_ore_double(sum(to_double(line["debit_amount"]) - to_double(line["credit_amount"]) for line in lines)) == 0
    if reverse_charge:
      assert to_double(find(lines, "4426")["debit_amount"]) == 100.4


@pytest.mark.parametrize(
  ("amount", "currency", "expected_base"),
  [(0.5, "SEK", 100), (-0.5, "SEK", 100), (0.51, "SEK", 100.51), (100, "SEK", 200), (0.5, "EUR", 100.5)],
)
async def test_limits_the_rc_exclusion_to_editor_rounding(captured: Captured, amount: float, currency: str, expected_base: float) -> None:
  # The payload of the TS case (whatever the adjustment's raw rate, reverse charge sends it at vat_rate 0 with the
  # self-assessed rate defaulting to 25 %).
  payload_items = [
    {"description": "Purchase", "amount": 100, "account_number": "6110", "vat_rate": 0, "reverse_charge_rate": 0.25},
    {"description": "Adjustment", "amount": amount, "account_number": "3740", "vat_rate": 0, "reverse_charge_rate": 0.25},
  ]
  invoice = make_supplier_invoice(
    currency=currency,
    exchange_rate=1,
    subtotal=100 + amount,
    total=100 + amount,
    remaining_amount=100 + amount,
    vat_amount=0,
    reverse_charge=True,
    vat_treatment="reverse_charge",
  )
  await create_supplier_invoice_registration_entry(None, "company-1", "user-1", invoice, saved(payload_items, rounded=False), "swedish_business")  # type: ignore[arg-type]
  lines = captured.inputs[0]["lines"]
  expected_vat = round_ore_double(expected_base * 0.25)
  assert to_double(find(lines, "4425")["debit_amount"]) == expected_base
  assert to_double(find(lines, "2647")["debit_amount"]) == expected_vat
