"""Fortnox documents as the migration's DTOs (src/lib/providers/fortnox/mapper.ts).

Stub (PLAN 4.10): import_export.api.14 ports the file.
Needed by bookkeeping.delta.16 (test_vat_arithmetic_doors.py) and import_export.api.03 (test_entity_mapper_parties.py).
"""

from typing import Any

from api.common.port_stub import PortStub


def map_fortnox_to_sales_invoice(raw: dict[str, Any]) -> dict[str, Any]:
  """mapFortnoxToSalesInvoice: a Fortnox invoice as a SalesInvoiceDto, under its TS keys."""
  raise PortStub("src/lib/providers/fortnox/mapper.ts:mapFortnoxToSalesInvoice")


def map_fortnox_to_supplier(raw: dict[str, Any]) -> dict[str, Any]:
  """mapFortnoxToSupplier: a Fortnox supplier as a SupplierDto, under its TS keys."""
  raise PortStub("src/lib/providers/fortnox/mapper.ts:mapFortnoxToSupplier")
