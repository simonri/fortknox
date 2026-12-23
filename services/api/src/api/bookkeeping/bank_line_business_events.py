"""The business events of a verifikat a person books on their own rows from a bank line or an underlag, for the posting
port (port of src/lib/bookkeeping/bank-line-business-events.ts): the single bank-line booking and the inbox book-direct
record the kind their verifikat's source type names (bank.categorized for a bank line, purchase.document_booked for an
inbox item), and the stornos of a bank line's or an inbox item's verifikat record ledger.storno. Pure: built only while
POSTING_EVENTS is shadow or strict, never while it is off.

No category and no mapping version: the person typed the rows, no rule made them, and an account is never read as a
category. No moms: the event does not read accounts. No party: a bank line names none. A key the TS left undefined is
absent from `evidence`.
"""

from collections.abc import Mapping
from typing import Any, Literal, TypedDict

from api.bookkeeping.link_basis import LinkBasisColumns
from api.currency.currency_utils import resolve_sek_amount_or_null


class OwnRowsPostingContext(TypedDict, total=False):
  """What a door saw when it booked a bank line or an underlag on the person's own rows: `link_basis` the basis resolved
  in its request, `inbox_item_id` the inbox item the booking started from, `document_id` the underlag it was made from,
  when the door has it (an inbox item's document)."""

  link_basis: LinkBasisColumns | None
  inbox_item_id: str | None
  document_id: str | None


def _present(evidence: Mapping[str, Any]) -> dict[str, Any]:
  return {key: value for key, value in evidence.items() if value is not None}


def _evidence_of(context: OwnRowsPostingContext) -> tuple[dict[str, Any], str | None]:
  basis = context.get("link_basis")
  link_evidence = basis["link_evidence"] if basis else None
  evidence = {
    "inbox_item_id": context.get("inbox_item_id"),
    "link_basis": basis["link_basis"] if basis else None,
    "link_evidence": link_evidence,
  }
  return evidence, (link_evidence or {}).get("pending_operation_id")


def bank_line_booking_business_event(transaction: Mapping[str, Any], context: OwnRowsPostingContext | None = None) -> dict[str, Any]:
  """bankLineBookingBusinessEvent: a bank line booked on the person's own rows (kind bank.categorized), dated the bank
  line's date. The bank line is the subject, its amount in its currency and in SEK the magnitudes, its sign the
  direction."""
  context = context or {}
  amount = transaction["amount"]
  sek = resolve_sek_amount_or_null(amount, transaction.get("amount_sek"), transaction.get("currency"), transaction.get("exchange_rate"))
  evidence, pending_operation_id = _evidence_of(context)
  document_id = context.get("document_id")
  return {
    "kind": "bank.categorized",
    "category": None,
    "occurredOn": transaction["date"],
    "subject": {"type": "transaction", "id": transaction["id"]},
    "currency": "SEK" if transaction.get("currency") is None else transaction["currency"],
    "amount": abs(amount),
    "amountSek": None if sek is None else abs(sek),
    "taxAmounts": [],
    "evidence": _present(
      {"direction": "out" if amount < 0 else "in", "document_id": document_id if document_id is not None else transaction.get("document_id"), **evidence}
    ),
    "pendingOperationId": pending_operation_id,
    "mappingVersion": None,
    "jurisdiction": "SE",
  }


def inbox_item_booking_business_event(inbox_item_id: str, occurred_on: str, context: OwnRowsPostingContext | None = None) -> dict[str, Any]:
  """inboxItemBookingBusinessEvent: an underlag from the inbox booked on the person's own rows without a bank line of its
  own (kind purchase.document_booked), dated the verifikat's date: the inbox item is the subject. No amounts: the rows
  are the person's, and the underlag's own figures are a reading of the document, not a booking."""
  context = context or {}
  evidence, pending_operation_id = _evidence_of({**context, "inbox_item_id": inbox_item_id})
  return {
    "kind": "purchase.document_booked",
    "category": None,
    "occurredOn": occurred_on,
    "subject": {"type": "inbox_item", "id": inbox_item_id},
    "taxAmounts": [],
    "evidence": _present({"document_id": context.get("document_id"), **evidence}),
    "pendingOperationId": pending_operation_id,
    "mappingVersion": None,
    "jurisdiction": "SE",
  }


def own_rows_storno_business_event(
  subject_type: Literal["transaction", "inbox_item"], subject_id: str, occurred_on: str, link_basis: LinkBasisColumns
) -> dict[str, Any]:
  """ownRowsStornoBusinessEvent: the event of a storno of a bank line's or an inbox item's verifikat (kind ledger.storno,
  linked with role reversal), dated the day it is made; the subject is the record whose booking is reversed. No party, no
  amount and no rule version: a storno mirrors its original's lines. A storno a person asks for records user_created; one
  a door makes of its own accord records system_derived."""
  link_evidence = link_basis["link_evidence"]
  return {
    "kind": "ledger.storno",
    "occurredOn": occurred_on,
    "subject": {"type": subject_type, "id": subject_id},
    "evidence": _present({"link_basis": link_basis["link_basis"], "link_evidence": link_evidence}),
    "pendingOperationId": (link_evidence or {}).get("pending_operation_id"),
    "jurisdiction": "SE",
  }


def bank_line_storno_business_event(transaction_id: str, occurred_on: str, link_basis: LinkBasisColumns) -> dict[str, Any]:
  """bankLineStornoBusinessEvent: own_rows_storno_business_event of a bank line."""
  return own_rows_storno_business_event("transaction", transaction_id, occurred_on, link_basis)
