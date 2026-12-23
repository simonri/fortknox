"""Owner stubs the supplier-invoice payment builders call (bookkeeping.api.07's early port of supplier-invoice-entries.ts
and supplier-payment-lines.ts), faked with their TS bodies only while they are still PortStubs (fake_while_stubbed):
purchasing's isSupplierInvoiceRoundingItem and supplierInvoiceDisplayFigures, vat's treatmentDeductsInputVat and the
account-vat-treatment.ts helpers the reverse charge reads a momskod with, plus the
invoice fakes (ledger's currency helpers and dimension resolver, invoicing's getDisplayTotal)."""

from typing import Any

import pytest
from api.money import ORE_ROUNDING_ACCOUNT, to_double
from api.supplier_invoices import service as purchasing
from api.tests.bookkeeping.booking_template_fakes import fake_vat_treatment_stubs
from api.tests.bookkeeping.invoice_fakes import fake_invoice_owner_stubs, get_display_total
from api.tests.tenancy.conftest import fake_while_stubbed
from api.vat import service as vat


def is_supplier_invoice_rounding_item(item: Any, amount: Any, currency: str | None) -> bool:
  """supplier-invoices/rounding-item.ts isSupplierInvoiceRoundingItem."""
  return (
    currency == "SEK"
    and item.get("account_number") == ORE_ROUNDING_ACCOUNT
    and item.get("vat_rate") is not None
    and to_double(item["vat_rate"]) == 0
    and abs(to_double(amount)) <= 0.5
  )


def supplier_invoice_display_figures(invoice: Any) -> dict[str, Any]:
  """supplier-invoices/display-figures.ts supplierInvoiceDisplayFigures."""
  rounding = get_display_total(invoice, {"ore_rounding": False})
  return {"exactTotal": invoice["total"], "rounding": rounding, "toPay": rounding["displayed"]}


def treatment_deducts_input_vat(vat_treatment: str | None) -> bool:
  """vat/supplier-invoice-line-checks.ts treatmentDeductsInputVat."""
  return (vat_treatment or "") not in ("exempt", "export")


def fake_supplier_owner_stubs(monkeypatch: pytest.MonkeyPatch) -> None:
  fake_invoice_owner_stubs(monkeypatch)
  fake_vat_treatment_stubs(monkeypatch)
  fake_while_stubbed(monkeypatch, purchasing, "is_supplier_invoice_rounding_item", is_supplier_invoice_rounding_item, {}, 0, "SEK")
  fake_while_stubbed(monkeypatch, purchasing, "supplier_invoice_display_figures", supplier_invoice_display_figures, {"total": 1, "currency": "SEK"})
  fake_while_stubbed(monkeypatch, vat, "treatment_deducts_input_vat", treatment_deducts_input_vat, None)
