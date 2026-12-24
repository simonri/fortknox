"""The posted half of src/lib/supplier-invoices/__tests__/review-preview-matches-booking.test.ts (3, crm#1190): the
"Verifikation som bokförs" preview of the review dialog dropped the moms of every row below zero (a rabatt row) before
summing per rate, so 2641 came out too high and the preview did not balance, while the verifikat posted was right.

The TS rendered the preview and posted the registration of the same form rows, and held one to the other. The preview half
is apps/web/src/components/suppliers/SupplierInvoiceReviewContent.test.tsx ("rows below zero"), against the same rows and
the same lines as here: keep the literals of the two files identical.
"""

from typing import Any

import pytest
from api.bookkeeping import chart_vat_treatments
from api.bookkeeping.supplier_invoice_entries import create_supplier_invoice_registration_entry
from api.money import round_ore_double, to_double
from api.tests.bookkeeping.invoice_fakes import Captured, make_captured
from api.tests.bookkeeping.supplier_fakes import fake_supplier_owner_stubs
from api.tests.fixtures.accounted_rows import make_supplier_invoice

pytestmark = pytest.mark.asyncio

type Line = tuple[str, float, float]


@pytest.fixture
def captured(monkeypatch: pytest.MonkeyPatch) -> Captured:
  state = make_captured(monkeypatch)
  fake_supplier_owner_stubs(monkeypatch)

  async def no_momskoder(_session: Any, _company_id: Any) -> dict[str, Any]:
    return {}

  monkeypatch.setattr(chart_vat_treatments, "fetch_chart_vat_treatments", no_momskoder)
  return state


async def booked(captured: Captured, form_rows: list[tuple[str, float, str, float]], treatment: str = "standard_25") -> tuple[list[Line], float, float]:
  """Register the form's rows the way the create path stores them: the verifikat's lines, the total and the moms."""
  items = [
    {
      "id": f"item-{i}",
      "supplier_invoice_id": "invoice-1",
      "sort_order": i,
      "description": description,
      "account_number": account,
      "line_total": round_ore_double(amount),
      "quantity": 1,
      "unit_price": amount,
      "unit": "st",
      "vat_code": None,
      "vat_rate": rate,
      "vat_amount": round_ore_double(round_ore_double(amount) * rate),
      "reverse_charge_rate": None,
      "created_at": "2026-10-01T00:00:00Z",
    }
    for i, (description, amount, account, rate) in enumerate(form_rows)
  ]
  subtotal = round_ore_double(sum(to_double(item["line_total"]) for item in items))
  vat = round_ore_double(sum(to_double(item["vat_amount"]) for item in items))
  total = round_ore_double(subtotal + vat)
  invoice = make_supplier_invoice(subtotal=subtotal, vat_amount=vat, total=total, remaining_amount=total, reverse_charge=False, vat_treatment=treatment)
  await create_supplier_invoice_registration_entry(None, "company-1", "user-1", invoice, items, "swedish_business")  # type: ignore[arg-type]
  lines = [(line["account_number"], to_double(line["debit_amount"]), to_double(line["credit_amount"])) for line in captured.inputs[-1]["lines"]]
  return [line for line in lines if line[1] != 0 or line[2] != 0], total, vat


def net(lines: list[Line], account: str | None = None) -> float:
  return round_ore_double(sum(debit - credit for number, debit, credit in lines if account in (None, number)))


class TestReviewPreviewEqualsThePostedRegistrationVerifikat:
  async def test_the_reported_mobile_subscription_rabatt_rows_lower_2641_to_74_75_and_both_sides_are_1024(self, captured: Captured) -> None:
    lines, total, vat = await booked(
      captured,
      [
        ("Abonnemang", 449, "6212", 0.25),
        ("Rabatt under bindningstid", -50, "6212", 0.25),
        ("Abonnemangsrabatt", -100, "6212", 0.25),
        ("Månadsbetalning mobil", 650, "2410", 0),
        # The editor's rounding row (oreRounding on), which buildSupplierInvoicePayload adds to the payload.
        ("Öresavrundning", 0.25, "3740", 0),
      ],
    )
    assert (vat, total) == (74.75, 1024)
    assert lines == [("6212", 299, 0), ("2410", 650, 0), ("3740", 0.25, 0), ("2641", 74.75, 0), ("2440", 0, 1024)]
    assert net(lines) == 0

  async def test_a_leverantorskreditfaktura_keyed_in_as_an_invoice_credits_2641_and_debits_2440_by_the_total(self, captured: Captured) -> None:
    lines, total, _ = await booked(captured, [("Retur", -800, "5410", 0.25), ("Retur frakt", -100, "6212", 0.25)])
    assert total == -1125
    assert lines == [("5410", 0, 800), ("6212", 0, 100), ("2641", 0, 225), ("2440", 1125, 0)]
    assert net(lines, "2440") == -total
    assert net(lines) == 0

  async def test_mixed_rates_one_2641_line_per_rate_on_its_own_side(self, captured: Captured) -> None:
    lines, total, vat = await booked(
      captured,
      [
        ("Kontorsmaterial", 800, "6110", 0.25),
        ("Rabatt", -200, "6110", 0.25),
        ("Varor 12 %", 300, "4010", 0.12),
        ("Retur 12 %", -500, "4010", 0.12),
        ("Tidningar", 100, "6970", 0.06),
      ],
    )
    assert (vat, total) == (132, 632)
    assert lines == [
      ("6110", 600, 0),
      ("4010", 0, 200),
      ("6970", 100, 0),
      ("2641", 150, 0),
      ("2641", 0, 24),
      ("2641", 6, 0),
      ("2440", 0, 632),
    ]
    assert net(lines, "2641") == vat
    assert net(lines, "2440") == -total
    assert net(lines) == 0
