"""Parity of purchasing.api.06 with Accounted (recorded by docs/port/tools/parity/record_purchasing_api06.py):
lib/supplier-invoices/rounding-item.ts, payment-details-backfill.ts (the pure exports) and display-figures.ts.

supplierInvoiceDisplayFigures runs over invoicing's getDisplayTotal, which is still a PortStub: it is faked with its
TS body while it is one (fake_if_stubbed), so this checks the composition now and the real port once invoicing lands.
getDisplayTotal's port spells the delta `rounding_delta`; the comparison maps it back to the TS key.

Cases whose IBAN carries U+0085 are left out: banking's normalize_iban (api.cash_accounts.ledger_slots) strips it as
whitespace where normalizeIban's JS `\\s` keeps it (docs/port/FOLLOWUPS.md, purchasing.api.06).
"""

import dataclasses
import json
from collections.abc import Callable
from typing import Any

import pytest
from api.invoices import service as invoicing
from api.money import from_double
from api.supplier_invoices.display_figures import supplier_invoice_display_figures
from api.supplier_invoices.payment_details_backfill import plan_supplier_payment_backfill
from api.supplier_invoices.rounding_item import is_supplier_invoice_rounding_item, supplier_invoice_rounding_item
from api.tests.bookkeeping.invoice_fakes import get_display_total
from api.tests.ledger.owner_fakes import fake_if_stubbed
from api.transactions.payments.payment_details import clean_supplier_payment_details, is_valid_bic, is_valid_iban


def _decimals(value: Any) -> Any:
  if isinstance(value, float):
    return from_double(value)
  if isinstance(value, dict):
    return {k: _decimals(v) for k, v in value.items()}
  return value


@pytest.mark.parametrize(
  ("name", "fn"),
  [
    ("supplier_invoice_rounding_item", supplier_invoice_rounding_item),
    ("is_supplier_invoice_rounding_item", is_supplier_invoice_rounding_item),
    ("is_valid_iban", is_valid_iban),
    ("is_valid_bic", is_valid_bic),
    ("clean_supplier_payment_details", clean_supplier_payment_details),
    ("plan_supplier_payment_backfill", plan_supplier_payment_backfill),
  ],
)
def test_matches_ts(name: str, fn: Callable[..., Any], parity_fixture: Any, assert_parity: Any) -> None:
  fixture = parity_fixture(f"purchasing/{name}.expected.json.gz")
  kept = [case for case in fixture.cases if "\\u0085" not in json.dumps(case.args, default=str)]
  assert_parity(fn, dataclasses.replace(fixture, cases=kept))


def test_supplier_invoice_display_figures_matches_ts(monkeypatch: pytest.MonkeyPatch, parity_fixture: Any, assert_parity: Any) -> None:
  fake_if_stubbed(monkeypatch, invoicing, "get_display_total", get_display_total)

  def figures(invoice: dict[str, Any]) -> dict[str, Any]:
    out = _decimals(dict(supplier_invoice_display_figures(invoice)))
    rounding = out["rounding"]
    out["rounding"] = {"displayed": rounding["displayed"], "roundingDelta": rounding["rounding_delta"], "applies": rounding["applies"]}
    return out

  assert_parity(figures, parity_fixture("purchasing/supplier_invoice_display_figures.expected.json.gz"))
