"""Which kind of document an inbox item is, for the list-row badge and the type filter (port of
src/lib/documents/inbox-kind.ts, ported early by documents.api.01; the web copy is
apps/web/src/lib/documents/inbox-kind.ts, where Accounted's tests run verbatim).

Two sources, in priority order: kind_hint (what was declared: the +lev / +ver plus-address tag, the type Arkiv
queued the document as, or a person's type in Dokument), then extracted_data.documentKind (the AI classification). A
supplier invoice whose read net or VAT is below zero credits an earlier invoice, whatever the label. Anything outside
the known vocabulary resolves to None and shows nothing, rather than guessing.
"""

import math
from typing import Any, Literal, TypeGuard

type InboxDocumentKind = Literal["receipt", "supplier_invoice", "credit_note", "government_letter", "other"]
INBOX_DOCUMENT_KINDS: tuple[InboxDocumentKind, ...] = ("receipt", "supplier_invoice", "credit_note", "government_letter", "other")

# 'underlag' is everything booked as a verifikat of its own: receipts, government letters and other documents. A
# credit note belongs with the supplier invoices: it is handled on the invoice it credits.
type InboxKindFilter = Literal["all", "supplier_invoice", "underlag"]
INBOX_KIND_FILTERS: tuple[InboxKindFilter, ...] = ("all", "supplier_invoice", "underlag")


def is_inbox_document_kind(value: Any) -> TypeGuard[InboxDocumentKind]:
  return isinstance(value, str) and value in INBOX_DOCUMENT_KINDS


def _is_negative(value: Any) -> bool:
  """`typeof value === 'number' && Number.isFinite(value) && value < 0`: a JSON number, never a numeric string."""
  if isinstance(value, bool) or not isinstance(value, int | float):
    return False
  return math.isfinite(value) and value < 0


def reads_as_credit(extracted: dict[str, Any] | None, *, labelled: bool) -> bool:
  """Whether the read totals are a credit's. A labelled supplier invoice counts with any of total, net or VAT below
  zero. An unlabelled reading needs the net or the VAT: a lone negative total is as often a bank statement's balance
  as a credit."""
  totals = extracted.get("totals") if isinstance(extracted, dict) else None
  if not isinstance(totals, dict):
    return False
  if _is_negative(totals.get("subtotal")) or _is_negative(totals.get("vatAmount")):
    return True
  return labelled and _is_negative(totals.get("total"))


def resolve_inbox_kind(item: dict[str, Any]) -> InboxDocumentKind | None:
  """The kind to show for an item: the declared hint first, then the AI's."""
  hint_value = item.get("kind_hint")
  hint: InboxDocumentKind | None = hint_value if is_inbox_document_kind(hint_value) else None
  if hint == "receipt":
    return hint
  extracted = item.get("extracted_data")
  ai_kind = extracted.get("documentKind") if isinstance(extracted, dict) else None
  read: InboxDocumentKind | None = ai_kind if is_inbox_document_kind(ai_kind) else None
  if read == "credit_note" and hint in (None, "supplier_invoice"):
    return "credit_note"
  kind = hint if hint is not None else read
  if kind == "supplier_invoice" and reads_as_credit(extracted, labelled=True):
    return "credit_note"
  if kind is None and reads_as_credit(extracted, labelled=False):
    return "credit_note"
  return kind


def matches_inbox_kind_filter(kind: InboxDocumentKind | None, filter_: InboxKindFilter) -> bool:
  """Whether a resolved kind passes the type filter. An unclassified item (None) only passes 'all'."""
  if filter_ == "all":
    return True
  if kind is None:
    return False
  supplier_side = kind in ("supplier_invoice", "credit_note")
  if filter_ == "supplier_invoice":
    return supplier_side
  return not supplier_side
