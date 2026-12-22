"""What a credit note is (port target of src/lib/bookkeeping/credit-note-state.ts, bookkeeping.api.14).

A non-throwing stub until bookkeeping ports the file: integrations_core's payment links read the predicate on every
invoice send (integrations_core.delta.05), so it carries the TS body rather than raising PortStub.
"""

from collections.abc import Mapping
from decimal import Decimal
from typing import Any

from api.common.js_json import js_to_number


def is_credit_note_document(invoice: Mapping[str, Any]) -> bool:
  """isCreditNoteDocument: an invoice that links its original (credited_invoice_id) or totals below zero.

  `!!invoice.credited_invoice_id || Number(invoice.total ?? 0) < 0`."""
  if invoice.get("credited_invoice_id"):
    return True
  total = invoice.get("total")
  if total is None:
    return False
  if isinstance(total, str):
    return js_to_number(total) < 0
  if isinstance(total, bool | int | float | Decimal):
    return total < 0
  return False  # Number(object) is NaN, which is not below zero


def is_settled_credit_note(invoice: Mapping[str, Any]) -> bool:
  """isSettledCreditNote: a kreditfaktura the provider migration imported as settled. Accounted issues its own credit
  notes as 'sent' and reserves 'credited' for the invoice a credit note reverses; the migration gives every imported
  credit note 'credited', already netted into the balance of the invoice it credits, so reading it like an original
  counts each credit a second time."""
  return invoice.get("status") == "credited" and is_credit_note_document(invoice)
