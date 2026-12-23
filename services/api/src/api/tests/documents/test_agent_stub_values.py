"""Parity pin for the agent value documents.tests.01 copied into agent's service module (RULINGS ruling 1)."""

from api.agent.service import NEEDS_DOC_SOURCE_TYPES


def test_needs_doc_source_types_matches_worklist_types_ts() -> None:
  # src/lib/worklist/types.ts: export const NEEDS_DOC_SOURCE_TYPES = ['manual', 'bank_transaction',
  # 'supplier_invoice_registered', 'supplier_invoice_paid', 'supplier_invoice_cash_payment', 'import', 'webshop_order',
  # 'pos_daily_sales', 'inbox_item'] as const (f55bc8614)
  assert NEEDS_DOC_SOURCE_TYPES == (
    "manual",
    "bank_transaction",
    "supplier_invoice_registered",
    "supplier_invoice_paid",
    "supplier_invoice_cash_payment",
    "import",
    "webshop_order",
    "pos_daily_sales",
    "inbox_item",
  )
