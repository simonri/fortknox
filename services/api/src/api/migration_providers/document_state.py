"""What a provider's document is, the one reading every provider mapper asks for (port of
src/lib/providers/document-state.ts, ported early by import_export.api.13).

The mappers read the facts off their own wire format; the rule that decides what those facts mean lives here:
- what a document is outranks its amounts: a voided document is cancelled and an unissued one a draft, whatever its
  balance says;
- a document is a credit note when the provider flags it as one, or when its payable total is negative, the only signal
  several payloads carry at all;
- an unissued credit note is a credit note, and stays a draft: it has reduced nothing yet."""

from decimal import Decimal
from typing import Literal, NamedTuple

from api.migration_providers.entity_mapper import CREDIT_NOTE_TYPE_CODE


class DocumentState(NamedTuple):
  invoice_type_code: str | None
  """381 for a credit note, None for an ordinary invoice."""
  status: Literal["cancelled", "draft", "credited"] | None
  """What the document's nature settles. None for an issued, ordinary invoice: its status comes from the provider's
  lifecycle and payment fields."""


def document_state(*, issued: bool, cancelled: bool, credit_flag: bool, total: Decimal, payment_stated: bool = False) -> DocumentState:
  """documentState.

  `issued` is False only when the source states the document never went out: a wrong draft is the expensive way round.
  `payment_stated` is a payment enum or flag, never a balance: money moved, so the document went out whatever its status
  claims, unless there is no amount to pay. `credit_flag` says this document IS a credit note; a status saying it HAS BEEN
  credited describes the original and must not be passed here."""
  invoice_type_code = CREDIT_NOTE_TYPE_CODE if credit_flag or total < 0 else None
  if cancelled:
    return DocumentState(invoice_type_code, "cancelled")
  if not issued and not (payment_stated and total != 0):
    return DocumentState(invoice_type_code, "draft")
  return DocumentState(invoice_type_code, "credited" if invoice_type_code else None)


class StatedPayment(NamedTuple):
  """A document's payment fields as a mapper read them."""

  paid: bool
  balance: Decimal


def document_payment(document: DocumentState, total: Decimal, stated: StatedPayment) -> StatedPayment:
  """documentPayment: an unissued document has been invoiced to nobody, so it settled nothing and owes its whole total."""
  return StatedPayment(paid=False, balance=total) if document.status == "draft" else stated
