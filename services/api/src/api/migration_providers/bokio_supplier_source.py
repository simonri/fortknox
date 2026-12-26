"""What is kept of a Bokio supplier invoice as provenance (port of
src/extensions/general/arcim-migration/lib/bokio-supplier-source.ts)."""

from collections.abc import Mapping
from typing import Any

from api.migration_providers.entity_mapper import CREDIT_NOTE_TYPE_CODE
from api.money import from_double, to_double


def bokio_supplier_source(dto: Mapping[str, Any], supplier_id: str) -> dict[str, Any]:
  """Only identifiers and the evidence decision are retained, never the raw payload. A fact the source did not state is
  left out, as JSON left the TS's undefined out."""
  upload_refs = (dto.get("_raw") or {}).get("uploadRefs") or []
  source = {
    "id": dto["id"],
    "supplier_id": supplier_id,
    "invoice_number": dto.get("invoiceNumber") or None,
    "invoice_date": dto["issueDate"],
    "total": abs(from_double(to_double(dto["legalMonetaryTotal"]["payableAmount"]["value"]))),
    "currency": dto["currencyCode"],
    "is_credit_note": dto.get("invoiceTypeCode") == CREDIT_NOTE_TYPE_CODE,
    "upload_ids": [ref["id"] for ref in upload_refs if isinstance(ref.get("id"), str) and ref["id"]],
  }
  stated = {
    "remaining_amount": (dto["paymentStatus"].get("balance") or {}).get("value"),
    "voucher": dto.get("sourceVoucher"),
    "vat_source": (dto.get("supplierEvidence") or {}).get("vatSource"),
  }
  return source | {key: value for key, value in stated.items() if value is not None}
