"""src/lib/invoices/seller-vat-number.ts and credit-note-send-mode.ts (ported early by invoicing.api.01).

A momsregistrerad seller must state its momsregistreringsnummer on every faktura (ML 17 kap. 24 §); credit notes,
proformas, quotes and delivery notes are exempt (see the TS comment).
"""

from collections.abc import Mapping
from typing import Any, Literal

from api.bookkeeping.credit_note_state import is_credit_note_document
from api.common.zod import js_trim


def invoice_requires_seller_vat_number(invoice: Mapping[str, Any]) -> bool:
  return not is_credit_note_document(invoice) and invoice.get("document_type") not in ("delivery_note", "proforma", "quote")


def has_required_seller_vat_number(company: Mapping[str, Any], invoice: Mapping[str, Any]) -> bool:
  if not invoice_requires_seller_vat_number(invoice):
    return True
  if not company.get("vat_registered"):
    return True
  vat_number = company.get("vat_number")
  return isinstance(vat_number, str) and bool(js_trim(vat_number))


def get_credit_note_send_mode(*, customer_has_email: bool, is_sandbox: bool, can_email: bool) -> Literal["email", "manual"]:
  """credit-note-send-mode.ts getCreditNoteSendMode."""
  return "email" if customer_has_email and not is_sandbox and can_email else "manual"
