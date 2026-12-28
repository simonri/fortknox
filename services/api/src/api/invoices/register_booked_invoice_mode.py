"""src/lib/invoices/register-booked-invoice-mode.ts: the marker a staged operation carries when it registers an invoice
that is already booked (crm#1094) instead of creating one that gets booked: gnubok_register_booked_invoice under the
create_invoice pending type, and gnubok_register_booked_supplier_invoice under create_supplier_invoice_from_inbox. Each
shares its pending type, so every surface that tells them apart reads this one marker."""

from collections.abc import Mapping
from typing import Any, Literal

type RegisterBookedInvoiceMode = Literal["register_booked"]

REGISTER_BOOKED_INVOICE_MODE: RegisterBookedInvoiceMode = "register_booked"


def is_register_booked_invoice_params(params: Mapping[str, Any] | None) -> bool:
  """isRegisterBookedInvoiceParams: the params or preview of a staged registration of an already-booked invoice."""
  return params is not None and params.get("mode") == REGISTER_BOOKED_INVOICE_MODE


type RegisterBookedLedger = Literal["customer", "supplier"]
"""The reskontra a registration of an already-booked invoice goes into."""

_REGISTER_BOOKED_PENDING_TYPES: Mapping[str, RegisterBookedLedger] = {
  "create_invoice": "customer",
  "create_supplier_invoice_from_inbox": "supplier",
}


def register_booked_ledger_of(operation_type: str, params: Mapping[str, Any] | None) -> RegisterBookedLedger | None:
  """registerBookedLedgerOf: which reskontra a staged operation registers an already-booked invoice into, or None when it
  does not."""
  return _REGISTER_BOOKED_PENDING_TYPES.get(operation_type) if is_register_booked_invoice_params(params) else None
