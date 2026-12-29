"""The provider invoice mappers and the invoice-line planner against Accounted's
(docs/port/tools/parity/record_import_export_invoice_mappers.py)."""

import dataclasses
from typing import Any

from api.migration_providers.complete_invoice_lines import LeftAlone, plan_invoice_line_completion
from api.migration_providers.entity_mapper import MappedInvoice, map_sales_invoice, map_supplier_invoice


def _mapped(result: MappedInvoice) -> dict[str, Any]:
  return {
    "invoice": result.invoice,
    "items": result.items,
    "fxUnresolved": dataclasses.asdict(result.fx_unresolved) if result.fx_unresolved else None,
    "vatUnresolved": result.vat_unresolved,
    "creditNoteUnlinked": result.credit_note_unlinked,
    "creditedInvoiceRef": result.credited_invoice_ref,
  }


def _sales(dto: dict[str, Any], rates: dict[str, Any]) -> dict[str, Any]:
  return _mapped(map_sales_invoice(dto, "user", "company", "customer", rates))


def _supplier(dto: dict[str, Any], rates: dict[str, Any]) -> dict[str, Any]:
  result = map_supplier_invoice(dto, "user", "company", "supplier", rates)
  return {**_mapped(result), "rowsMismatch": result.rows_mismatch, "rowsUnaccounted": result.rows_unaccounted}


def _plan(row: Any, dto: dict[str, Any]) -> dict[str, Any]:
  result = plan_invoice_line_completion(row, dto, "company")
  if isinstance(result, LeftAlone):
    return {"reason": result.reason}
  return {"items": result.items, "header": result.header, "vatUnresolved": result.vat_unresolved}


def test_map_sales_invoice(parity_fixture: Any, assert_parity: Any) -> None:
  assert_parity(_sales, parity_fixture("import_export/map_sales_invoice.expected.json.gz"), signed_zero=False)


def test_map_supplier_invoice(parity_fixture: Any, assert_parity: Any) -> None:
  assert_parity(_supplier, parity_fixture("import_export/map_supplier_invoice.expected.json.gz"), signed_zero=False)


def test_plan_invoice_line_completion(parity_fixture: Any, assert_parity: Any) -> None:
  assert_parity(_plan, parity_fixture("import_export/plan_invoice_line_completion.expected.json.gz"), signed_zero=False)
