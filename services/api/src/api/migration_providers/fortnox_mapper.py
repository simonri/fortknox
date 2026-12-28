"""Fortnox documents as the migration's DTOs (src/lib/providers/fortnox/mapper.ts).

Stub (PLAN 4.10): import_export.api.14 ports the file; fortnox_supplier_invoice_settled is ported early by
import_export.api.03.
Needed by bookkeeping.delta.16 (test_vat_arithmetic_doors.py) and import_export.api.03 (test_entity_mapper_parties.py).
"""

from typing import Any

from api.common.port_stub import PortStub
from api.migration_providers.amounts import read_number
from api.money import ORE_TOLERANCE


def map_fortnox_to_sales_invoice(raw: dict[str, Any]) -> dict[str, Any]:
  """mapFortnoxToSalesInvoice: a Fortnox invoice as a SalesInvoiceDto, under its TS keys."""
  raise PortStub("src/lib/providers/fortnox/mapper.ts:mapFortnoxToSalesInvoice")


def map_fortnox_to_supplier(raw: dict[str, Any]) -> dict[str, Any]:
  """mapFortnoxToSupplier: a Fortnox supplier as a SupplierDto, under its TS keys."""
  raise PortStub("src/lib/providers/fortnox/mapper.ts:mapFortnoxToSupplier")


def fortnox_supplier_invoice_settled(raw: dict[str, Any]) -> bool:
  """fortnoxSupplierInvoiceSettled: whether a supplier invoice or credit note's stated Balance is zero to the öre. Not
  "fully paid": a credit note's balance is never positive, so a part-refunded one would read as paid. An absent Balance
  says nothing and is not settled."""
  balance = read_number(raw, ["Balance"])
  return balance is not None and abs(balance) < ORE_TOLERANCE
